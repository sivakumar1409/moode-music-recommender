#!/usr/bin/env python3
"""deploy/alias.sh: the address with no port number (http://deeper.local/). Runs the script in its dry mode against
temporary folders (no nginx, systemctl or apt); the installer is not run."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def run(ngx, sysd, *args):
    env = dict(os.environ, ALIAS_DRY="1", ALIAS_NGINX_DIR=str(ngx), ALIAS_SYSTEMD_DIR=str(sysd))
    return subprocess.run(["bash", str(ROOT / "deploy" / "alias.sh"), *args], env=env, capture_output=True, text=True)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="alias-"))
    ngx, sysd = tmp / "nginx", tmp / "systemd"
    (ngx / "sites-enabled").mkdir(parents=True)
    sysd.mkdir()
    (ngx / "sites-enabled" / "moode.conf").write_text("# moOde's own site\n")

    r = run(ngx, sysd, "setup", "deeper", "8780")
    conf = ngx / "sites-enabled" / "musicrec-alias.conf"
    check(r.returncode == 0 and conf.exists(), "setup writes its own nginx site file")
    c = conf.read_text()
    check("server_name deeper.local;" in c and "proxy_pass http://127.0.0.1:8780;" in c and "@NAME@" not in c and "@PORT@" not in c,
          "it sends deeper.local to the player's port and leaves no placeholders")
    check("proxy_buffering off" in c and "proxy_read_timeout 3600s" in c and 'proxy_set_header Connection ""' in c,
          "live updates (the event stream) are not buffered or cut off")
    check("listen 80;" in c and "default_server" not in c, "it only answers its own name; any other name still goes to moOde")
    check((ngx / "sites-enabled" / "moode.conf").read_text() == "# moOde's own site\n", "moOde's own site file is not touched")
    u = (sysd / "musicrec-alias.service").read_text()
    check("alias-publish.sh deeper" in u and "@" not in u and str(ROOT) in u, "the announcement service names the alias and this project")

    before = conf.read_text()
    run(ngx, sysd, "setup", "deeper", "8780")
    check(conf.read_text() == before, "running it again changes nothing")
    run(ngx, sysd, "setup", "player", "9000")
    check("server_name player.local;" in conf.read_text() and "127.0.0.1:9000" in conf.read_text(), "another name and port replace the first")

    for bad in ("Deeper", "my player", "-x", "x-", "a.b", "x;y"):
        r = run(ngx, sysd, "setup", bad, "8780")
        check(r.returncode == 2, f"a bad name is refused: '{bad}'")
    check("server_name player.local;" in conf.read_text(), "and a refused name changes nothing")
    check(run(ngx, sysd, "setup", "deeper", "80x").returncode == 2, "a bad port is refused")
    check(run(ngx, sysd, "setup", "").returncode == 0, "an empty name is skipped, not an error")

    r = run(ngx, sysd, "remove")
    check(r.returncode == 0 and not conf.exists() and not (sysd / "musicrec-alias.service").exists(), "remove takes both files away")
    check((ngx / "sites-enabled" / "moode.conf").exists(), "and still leaves moOde's site alone")
    check(run(ngx, sysd, "remove").returncode == 0, "removing twice is fine")

    only_conf = tmp / "n2"
    (only_conf / "conf.d").mkdir(parents=True)
    run(only_conf, sysd, "setup", "deeper", "8780")
    check((only_conf / "conf.d" / "musicrec-alias.conf").exists(), "without sites-enabled it uses conf.d")
    nothing = tmp / "n3"
    nothing.mkdir()
    r = run(nothing, sysd, "setup", "deeper", "8780")
    check(r.returncode == 0 and "not set up" in r.stdout, "with no nginx folder it says so and carries on")

    pub = (ROOT / "deploy" / "alias-publish.sh").read_text()
    check("avahi-publish -a -R" in pub and "hostname -I" in pub, "the announcer publishes NAME.local with the Pi's current address")
    for f in ("alias.sh", "alias-publish.sh", "install.sh", "uninstall.sh"):
        p = ROOT / ("deploy/" + f if f.startswith("alias") else f)
        check(subprocess.run(["bash", "-n", str(p)]).returncode == 0, f"{f} is valid shell")
    inst = (ROOT / "install.sh").read_text()
    check("--no-alias" in inst and 'MUSICREC_ALIAS="$MUSICREC_ALIAS"' in inst and "alias.sh\" setup" in inst,
          "the installer has --alias / --no-alias, saves the choice and calls the script")
    check("alias.sh\" remove" in (ROOT / "uninstall.sh").read_text(), "the uninstaller removes the alias")
    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
