"""The environment table: which origin and path a deployment is served from.

Configuration is read once at import, so each case runs a fresh interpreter
with its own environment rather than reloading the module under pytest.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

PROBE = """
import json
from app import config
problem = None
try:
    config.require_settings()
except config.ConfigError as exc:
    problem = str(exc)
print(json.dumps({
    "env": config.ENV_NAME,
    "public": config.PUBLIC_BASE_URL,
    "path": config.PUBLIC_PATH,
    "cors": config.CORS_ORIGINS,
    "hwaccel": config.HWACCEL,
    "host": config.HOST,
    "port": config.PORT,
    "problem": problem,
}))
"""


def probe(**env):
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(("TVPS_", "PUBLIC_BASE_URL", "OVERLAY_HWACCEL"))}
    clean.update({"DB_ENABLED": "0", **env})
    # -I would also drop the backend from sys.path, so keep cwd as the import root
    # and stop a developer's real backend/.env from leaking into the result.
    out = subprocess.run(
        [sys.executable, "-c", "import dotenv; dotenv.load_dotenv = lambda *a, **k: None\n" + PROBE],
        cwd=BACKEND, env=clean, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_local_is_the_default_and_serves_under_the_prefix():
    r = probe()
    assert r["env"] == "local"
    assert r["public"] == "http://127.0.0.1:5173/tvpstudio"
    assert r["path"] == "/tvpstudio"
    assert "http://127.0.0.1:5173" in r["cors"]
    assert r["problem"] is None


def test_dev_uses_the_self_serve_domain():
    r = probe(TVPS_ENV="dev")
    assert r["public"] == "https://tvplus-self-serve-dev.samsungcloud.tv/tvpstudio"
    assert r["cors"] == ["https://tvplus-self-serve-dev.samsungcloud.tv"]
    assert r["problem"] is None


def test_an_environment_without_a_domain_refuses_to_start():
    """stg and prd have no domain yet. Starting anyway would publish manifests
    whose URLs point nowhere, so the process must stop and say why."""
    for name in ("stg", "prd"):
        r = probe(TVPS_ENV=name)
        assert r["problem"] and "TVPS_PUBLIC_ORIGIN" in r["problem"], name


def test_a_domain_supplied_in_env_completes_stg():
    r = probe(TVPS_ENV="stg", TVPS_PUBLIC_ORIGIN="https://stg.example.com/")
    assert r["public"] == "https://stg.example.com/tvpstudio"
    assert r["problem"] is None


def test_an_unknown_environment_refuses_to_start():
    r = probe(TVPS_ENV="production")
    assert r["problem"] and "TVPS_ENV" in r["problem"]


def test_explicit_public_base_url_bypasses_the_prefix():
    """Talking to the backend directly, with no nginx in front: no prefix, and
    overlay segment paths must then be unprefixed too."""
    r = probe(PUBLIC_BASE_URL="http://10.0.0.5:8030/")
    assert r["public"] == "http://10.0.0.5:8030"
    assert r["path"] == ""


def test_cors_override_and_server_defaults():
    r = probe(TVPS_CORS_ORIGINS="https://a.example, https://b.example/")
    assert r["cors"] == ["https://a.example", "https://b.example"]
    assert (r["host"], r["port"]) == ("127.0.0.1", 8030)
    assert r["hwaccel"] == "none", "servers have no Quick Sync; software is the safe default"


def test_overlay_segment_paths_stay_inside_the_prefix():
    """The bug this pins: segments were written as "/segment/...", which behind
    the load balancer resolves outside /tvpstudio and 404s every overlay."""
    code = ("from app import main;"
            "print(main.segment_path('ch', 2, 'ov', 205501))")
    for env, want in (({}, "/tvpstudio/segment/ch/2/ov/205501.ts"),
                      ({"PUBLIC_BASE_URL": "http://10.0.0.5:8030"},
                       "/segment/ch/2/ov/205501.ts")):
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("TVPS_", "PUBLIC_BASE_URL"))}
        clean.update({"DB_ENABLED": "0", **env})
        out = subprocess.run(
            [sys.executable, "-c",
             "import dotenv; dotenv.load_dotenv = lambda *a, **k: None\n" + code],
            cwd=BACKEND, env=clean, capture_output=True, text=True, check=True)
        assert out.stdout.strip() == want


def test_empty_env_lines_mean_unset_not_empty():
    """.env.example ships placeholders such as `OVERLAY_DATA_DIR=`. An empty
    path must not become the working directory, and an empty flag must not
    switch certificate checking off."""
    code = ("from app import config;"
            "print(config.DATA_DIR.name, config.LOG_DIR.name, config.VERIFY_TLS,"
            " config.DB_ENABLED, config.PORT, config.HWACCEL)")
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TVPS_")}
    clean.update({"OVERLAY_DATA_DIR": "", "OVERLAY_LOG_DIR": "", "OVERLAY_VERIFY_TLS": "",
                  "DB_ENABLED": "", "TVPS_PORT": "", "OVERLAY_HWACCEL": ""})
    out = subprocess.run(
        [sys.executable, "-c",
         "import dotenv; dotenv.load_dotenv = lambda *a, **k: None\n" + code],
        cwd=BACKEND, env=clean, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["data", "logs", "True", "True", "8030", "none"]
