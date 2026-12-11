# secbox

Lean, hardened Kali-rolling container toolbox for running security testing CLIs via `~/bin/secbox`.

## Build

```bash
secbox --build
# or directly:
docker build -t secbox:latest ~/Personal/hacks/docker/secbox
```

## Included Tools

- **Web & Network:** `nmap`, `ffuf`, `nuclei`, `httpx` (ProjectDiscovery), `katana`, `subfinder`, `feroxbuster`, `gobuster`, `sqlmap`, `nikto`, `wafw00f`, `sslscan`, `mitmproxy`, `tshark`, `tcpdump`, `wordlists`
- **Binary / RE / Forensics:** `gdb-multiarch`, `radare2`, `binwalk`, `python3-pwntools`, `binutils`, `checksec`, `patchelf`, `python3-ropgadget`, `xxd`, `exiftool`
- **Utilities:** `curl`, `wget`, `httpie`, `jq`, `ripgrep`, `dnsutils`, `netcat-openbsd`, `socat`, `git`, `python3`

## Usage

```bash
secbox nmap -sV -oN /work/scan.txt 10.0.0.5
secbox ffuf -u https://target.example/FUZZ -w /usr/share/wordlists/dirb/common.txt
secbox --status
secbox --shell
secbox --reset
secbox --stop
```

Files written to `/work` inside the container persist in `~/secbox-work` on the host (override with `SECBOX_WORK`).
