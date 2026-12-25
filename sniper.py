"""Oracle Always Free ARM (VM.Standard.A1.Flex) sniper.

Retries LaunchInstance every ~85s until capacity frees up, then waits for the
instance to reach RUNNING and prints its public IP.

Stop conditions:
  - launch succeeds -> waits for RUNNING -> writes result.json and exits 0
  - an A1.Flex instance already exists -> exits 0
  - a hard error (LimitExceeded / NotAuthorizedOrNotFound / bad config) -> exits 2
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
    """Return id of any running/provisioning A1.Flex instance, else None."""
    try:
        resp = oci.pagination.list_call_get_all_results(
            compute.list_instances,
            compartment_id=TENANCY_ID,
            availability_domain=ad,
        )
    except oci.exceptions.ServiceError as e:
        log(f"list_instances failed: {e.code} {e.message}")
        return None
    for inst in resp.data:
        if inst.shape == SHAPE and inst.lifecycle_state in (
            "RUNNING", "PROVISIONING", "STARTING", "CREATING_IMAGE",
            "MOVING", "STOPPING", "STOPPED", "STARTING",
        ):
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
        if inst.lifecycle_state in ("TERMINATED", "TERMINATING"):
            return inst, None
        time.sleep(10)
    return None, None


def main():
    log("=== sniper start ===")
    compute, vn = client()

    ads = [d.name for d in oci.pagination.list_call_get_all_results(
        oci.identity.IdentityClient(oci.config.from_file()).list_availability_domains,
        compartment_id=TENANCY_ID,
    ).data]
    log(f"availability domains: {ads}")

    attempt = 0
    pace = PACE_SECONDS
    deadline = time.time() + MAX_MINUTES * 60 if MAX_MINUTES > 0 else None
    while True:
        attempt += 1
        if deadline and time.time() >= deadline:
            log("time budget reached; next scheduled run continues")
            return 0
        for ad in ads:
            existing = find_existing(compute, ad)
            if existing:
                log(f"an A1.Flex instance already exists: {existing} (stopping)")
                inst, ip = wait_running(compute, vn, existing)
                if ip:
                    _finish(inst, ip)
                return 0

            # one launch request per round: Oracle rate-limits ~1 launch per 67-140s
            ocpus, mem = SIZES[(attempt - 1) % len(SIZES)]
            for ocpus, mem in [(ocpus, mem)]:
                details = oci.core.models.LaunchInstanceDetails(
                    compartment_id=TENANCY_ID,
                    availability_domain=ad,
                    display_name=DISPLAY_NAME,
                    shape=SHAPE,
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                        ocpus=ocpus, memory_in_gbs=mem
                    ),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(
                        image_id=IMAGE_ID
                    ),
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        subnet_id=SUBNET_ID, assign_public_ip=True
                    ),
                    metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
                )
                try:
                    inst = compute.launch_instance(
                        details, opc_retry_token=str(uuid.uuid4())
                    ).data
                except oci.exceptions.ServiceError as e:
                    msg = f"{e.status} {e.code} {e.message}".strip()
                    if e.status == 500 and "Out of host capacity" in (e.message or ""):
                        log(f"#{attempt} {ad} {ocpus}c/{mem}g -> out of capacity")
                        continue
                    if e.status == 429:
                        log(f"#{attempt} {ad} {ocpus}c/{mem}g -> rate limited (429), waiting 150s")
                        time.sleep(150)
                        continue
                    log(f"#{attempt} {ad} {ocpus}c/{mem}g -> HARD ERROR: {msg}")
                    return 2
                except Exception as e:  # noqa: BLE001
                    log(f"#{attempt} {ocpus}c/{mem}g -> exception: {e!r}")
                    time.sleep(30)
                    continue

                log(f"LAUNCHED {inst.id} ({ocpus} OCPU / {mem} GB) in {ad}")
                inst, ip = wait_running(compute, vn, inst.id)
                if inst is not None and inst.lifecycle_state == "RUNNING" and ip:
                    _finish(inst, ip)
                    return 0
                log("launched instance did not reach RUNNING with a public IP; retrying")
                break  # let next loop iteration re-check

        # gentle jitter so we don't hit the exact same second every time
        wait = pace + random.randint(0, 25)
        if deadline:
            wait = min(wait, max(1, deadline - time.time()))
        log(f"sleeping {wait:.0f}s ...")
        time.sleep(wait)


def _finish(inst, ip):
    data = {
        "id": inst.id,
        "display_name": inst.display_name,
        "shape": inst.shape,
        "ocpus": getattr(inst.shape_config, "ocpus", None),
        "memory_in_gbs": getattr(inst.shape_config, "memory_in_gbs", None),
        "availability_domain": inst.availability_domain,
        "public_ip": ip,
        "ssh": f"ssh -i ~/.oci/oci_api_key.pem opc@{ip}  # or ubuntu@",
        "time": datetime.now().isoformat(timespec="seconds"),
    }
    with open(RESULT_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    log("SUCCESS " + json.dumps(data))


if __name__ == "__main__":
    sys.exit(main())
