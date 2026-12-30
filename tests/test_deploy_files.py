"""Guards for the free Oracle Cloud deployment (deploy/oracle). Static checks: no Docker in CI."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_image_is_multi_arch_and_ships_deno():
    df = (ROOT / "Dockerfile").read_text()
    assert "--platform=" not in df, "a pinned platform breaks builds on the free Arm (aarch64) server"
    assert re.search(r"COPY --from=deno /deno /usr/local/bin/deno", df)
    assert "DENO_DIR=/tmp/deno" in df  # the container filesystem is read-only outside /data and /tmp


def test_compose_and_caddy_take_the_hostname_from_env():
    compose = (ROOT / "docker-compose.yml").read_text()
    assert 'API_HOST: "${API_HOST:-api.mtrends.online}"' in compose
    assert "YTDLP_LATEST" in compose
    assert "{$API_HOST:api.mtrends.online}" in (ROOT / "deploy" / "Caddyfile").read_text()


def test_oracle_scripts_are_valid_bash_and_never_print_the_secret():
    for name in ("install.sh", "update.sh", "cloud-init.sh"):
        p = ROOT / "deploy" / "oracle" / name
        subprocess.run(["bash", "-n", str(p)], check=True)
    install = (ROOT / "deploy" / "oracle" / "install.sh").read_text()
    assert "echo \"$SECRET\"" not in install and "chmod 600 .env" in install
    assert "--dport \"$port\" -j ACCEPT" in install  # Oracle images block 80/443 in iptables by default
