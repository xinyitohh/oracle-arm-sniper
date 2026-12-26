"""Oracle Always Free ARM (VM.Standard.A1.Flex) sniper.

Retries LaunchInstance every ~85s until capacity frees up, then waits for the
instance to reach RUNNING and prints its public IP.

Exit codes:
  0  an instance exists and is up -> result.json written
  2  hard error (LimitExceeded, auth, bad config) -> stop, a human has to look
  3  time budget reached, still no instance -> start the next run
Network errors, 429 and 5xx (including "out of capacity") are retried.
"""
import json
import os
import random
import sys
import time
import uuid
from datetime import datetime

import oci

TENANCY_ID = "ocid1.tenancy.oc1..aaaaaaaazjmyewugp2e6mpfjq2ho6svktb2eixjzopz7qjfhb2za4glkjdba"
SUBNET_ID = "ocid1.subnet.oc1.ap-singapore-1.aaaaaaaasokaxlm4cskf74kdyd43ejm3zsg5imht6xgdf75b5h7gkeqtz7gq"
IMAGE_ID = "ocid1.image.oc1.ap-singapore-1.aaaaaaaai73xqrxlgd7wbw6mym7af4ctzqzarx7wpnsfnfax2erudfmgu7na"
SSH_PUBLIC_KEY = (
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC0wBWJlFxYUisdrgMgzNEsDvr3zEC+CKZNLbU4DMoJ8cgjKd3ndUwPSyuR+PZv03bTl9uu9XsECRHi4vOOmPkpoiqRk8N3oJp3N7fTekqMl2/qahEwSs7GljMAaa8mHAwvwx9ZOnCfqtBeKcFLubpqtO0Ce0Hpq2YgLDciOS2tvsIXumZGKpOWT+QZ0CsyZbiKE5XMYhqG6YaSvS6eVaLHf8KEOmlN0DPv0QypQ/kGwkLxJyMxOLAfMdZnyTtGdDSib0GK/VVdBU0t/xWxrPJlVqkh8MZn+5ZeywKrH/8Nn8z69ypCA1BBvfYZQQ9w8Jc7ZG0v9OJ11eYeeYRSePNN ssh-key-2026-12-25"
)
SHAPE = "VM.Standard.A1.Flex"
# (ocpus, memory_gb) tried in order; 2/12 is the full Always Free allowance
SIZES = [(2, 12), (1, 6)]
DISPLAY_NAME = "oracle-server"
PACE_SECONDS = 85   # community-measured safe interval; don't go below ~85s
# For GitHub Actions: exit(0) after this many minutes so a scheduled run can hand
# over to the next one. 0 = run forever.
MAX_MINUTES = float(os.environ.get("SNIPER_MAX_MINUTES") or 0)
DONE, HARD_ERROR, TIME_UP = 0, 2, 3
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "sniper.log")
RESULT_FILE = os.path.join(BASE_DIR, "result.json")

os.environ.setdefault("OCI_CONFIG_FILE", os.path.expanduser("~/.oci/config"))


def log(msg):
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def client():
    cfg = oci.config.from_file()
    oci.config.validate_config(cfg)
    return oci.core.ComputeClient(cfg), oci.core.VirtualNetworkClient(cfg)


def find_existing(compute, ad):
    """Return the id of any non-terminated A1.Flex instance, else None.

    API errors propagate: if we cannot check, we must not launch.
    """
    resp = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=TENANCY_ID,
        availability_domain=ad,
    )
    for inst in resp.data:
        if inst.shape == SHAPE and inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst.id
    return None


def get_public_ip(compute, vn, instance_id):
    try:
        attachments = compute.list_vnic_attachments(
            compartment_id=TENANCY_ID, instance_id=instance_id
        ).data
        for att in attachments:
            vnic = vn.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                return vnic.public_ip
    except Exception as e:  # noqa: BLE001
        log(f"could not read public IP: {e}")
    return None


def wait_running(compute, vn, instance_id, timeout=600):
    start = time.time()
    last = None
    while time.time() - start < timeout:
        inst = compute.get_instance(instance_id).data
        if inst.lifecycle_state != last:
            log(f"state: {inst.lifecycle_state}")
            last = inst.lifecycle_state
        if inst.lifecycle_state == "RUNNING":
            time.sleep(10)  # give VNIC a moment
            return inst, get_public_ip(compute, vn, instance_id)
        if inst.lifecycle_state in ("TERMINATED", "TERMINATING", "STOPPING", "STOPPED"):
            return inst, None
        time.sleep(10)
    return None, None


def launch(compute, ad, ocpus, mem):
    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=TENANCY_ID,
        availability_domain=ad,
        display_name=DISPLAY_NAME,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=IMAGE_ID),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=SUBNET_ID, assign_public_ip=True
        ),
        metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
    )
    return compute.launch_instance(details, opc_retry_token=str(uuid.uuid4())).data


def settle(compute, vn, instance_id):
    """Wait for an existing instance. True once there is nothing left to hunt."""
    inst, ip = wait_running(compute, vn, instance_id)
    if inst is None or inst.lifecycle_state in ("TERMINATED", "TERMINATING"):
        return False
    _finish(inst, ip)
    return True


def is_hard(e):
    """4xx means our request or account is wrong; 409 and 429 pass with time."""
    return 400 <= e.status < 500 and e.status not in (409, 429)


def main():
    log("=== sniper start ===")
    try:
        compute, vn = client()
        identity = oci.identity.IdentityClient(oci.config.from_file())
    except Exception as e:  # noqa: BLE001
        log(f"bad OCI config: {e!r}")
        return HARD_ERROR

    ads = []
    attempt = 0
    deadline = time.time() + MAX_MINUTES * 60 if MAX_MINUTES > 0 else None
    while not (deadline and time.time() >= deadline):
        attempt += 1
        # one launch request per round: Oracle rate-limits ~1 launch per 67-140s
        ocpus, mem = SIZES[(attempt - 1) % len(SIZES)]
        tag = f"#{attempt} {ocpus}c/{mem}g"
        backoff = 0
        try:
            if not ads:
                ads = [d.name for d in oci.pagination.list_call_get_all_results(
                    identity.list_availability_domains, compartment_id=TENANCY_ID
                ).data]
                log(f"availability domains: {ads}")
            ad = ads[(attempt - 1) % len(ads)]
            existing = None
            for name in ads:
                existing = existing or find_existing(compute, name)
            if not existing:
                existing = launch(compute, ad, ocpus, mem).id
                log(f"LAUNCHED {existing} ({ocpus} OCPU / {mem} GB) in {ad}")
            if settle(compute, vn, existing):
                return DONE
            log(f"instance {existing} is not up yet; checking again")
        except oci.exceptions.ServiceError as e:
            if e.status == 500 and "Out of host capacity" in (e.message or ""):
                log(f"{tag} -> out of capacity")
            elif e.status == 429:
                log(f"{tag} -> rate limited (429), backing off")
                backoff = 150
            elif is_hard(e):
                log(f"{tag} -> HARD ERROR: {e.status} {e.code} {e.message}")
                return HARD_ERROR
            else:
                log(f"{tag} -> temporary error: {e.status} {e.code} {e.message}")
        except Exception as e:  # noqa: BLE001
            log(f"{tag} -> exception: {e!r}")

        # gentle jitter so we don't hit the exact same second every time
        wait = backoff + PACE_SECONDS + random.randint(0, 25)
        if deadline:
            wait = min(wait, max(1, deadline - time.time()))
        log(f"sleeping {wait:.0f}s ...")
        time.sleep(wait)

    log("time budget reached; the next run continues")
    return TIME_UP


def _finish(inst, ip):
    data = {
        "id": inst.id,
        "display_name": inst.display_name,
        "shape": inst.shape,
        "ocpus": getattr(inst.shape_config, "ocpus", None),
        "memory_in_gbs": getattr(inst.shape_config, "memory_in_gbs", None),
        "availability_domain": inst.availability_domain,
        "public_ip": ip,
        "ssh": f"ssh -i <your-private-key.key> ubuntu@{ip}",
        "time": datetime.now().isoformat(timespec="seconds"),
    }
    with open(RESULT_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    log("SUCCESS " + json.dumps(data))


if __name__ == "__main__":
    sys.exit(main())
