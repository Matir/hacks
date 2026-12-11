# Multi-stage lean Kali security testing toolbox for secbox
FROM kalilinux/kali-rolling:latest AS go-builder

RUN apt-get update && \
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    git \
    golang && \
  rm -rf /var/lib/apt/lists/*

ENV GOPATH=/opt/go
ENV GOBIN=/usr/local/bin

# ProjectDiscovery httpx (avoids collision with Python httpx) & katana
RUN go install -v github.com/projectdiscovery/httpx/cmd/httpx@latest && \
    CGO_ENABLED=1 go install -v github.com/projectdiscovery/katana/cmd/katana@latest

# --- Runtime image ---
FROM kalilinux/kali-rolling:latest

RUN apt-get update && \
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --no-install-suggests \
    # Base utilities
    ca-certificates \
    curl \
    dnsutils \
    file \
    git \
    httpie \
    iproute2 \
    iputils-ping \
    jq \
    less \
    libcap2-bin \
    netcat-openbsd \
    openssh-client \
    p7zip-full \
    python3 \
    python3-pip \
    python3-venv \
    ripgrep \
    socat \
    unzip \
    wget \
    # Web & network testing
    feroxbuster \
    ffuf \
    gobuster \
    mitmproxy \
    nikto \
    nmap \
    nuclei \
    sslscan \
    sqlmap \
    subfinder \
    tcpdump \
    tshark \
    wafw00f \
    wordlists \
    # Binary / RE / forensics
    binutils \
    binwalk \
    checksec \
    exiftool \
    gdb-multiarch \
    patchelf \
    python3-pwntools \
    python3-ropgadget \
    radare2 \
    xxd && \
  # Decompress rockyou if shipped compressed (optional, non-fatal)
  if [ -f /usr/share/wordlists/rockyou.txt.gz ]; then \
    gzip -dk /usr/share/wordlists/rockyou.txt.gz || true; \
  fi && \
  # Clean apt caches to keep image lean
  apt-get clean && \
  rm -rf /var/lib/apt/lists/*

# Copy Go-built tools from builder stage
COPY --from=go-builder /usr/local/bin/httpx /usr/local/bin/httpx
COPY --from=go-builder /usr/local/bin/katana /usr/local/bin/katana

# Pre-create non-root user (used on rootful Docker; rootless Podman maps UID 0 to host user)
RUN useradd -m -u 1000 -s /bin/bash secbox && \
    mkdir -p /work && \
    chown secbox:secbox /work

WORKDIR /work

CMD ["sleep", "infinity"]
