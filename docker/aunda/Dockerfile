# Aunda pentest toolbox — Kali-based image (no VM).
#   full toolset (default):  docker build -t aunda:latest docker/aunda
#   lean core only:          docker build -t aunda:latest --build-arg KALI_META= docker/aunda
# KALI_META pulls a Kali metapackage so every Kali CLI tool is available; it makes the image
# large (several GB). The explicit core tools + wordlists are always installed so even a lean
# build works. The `aunda` plugin runs each approved command with `docker exec` into this image.
ARG KALI_META=kali-linux-headless
FROM kalilinux/kali-rolling
ARG KALI_META

# Metapackage (recommends on, so the full tool set comes in) + an always-present core set and
# wordlists. rockyou ships gzipped, so unpack it once at build time.
RUN apt-get update \
 && apt-get install -y ${KALI_META} \
      nmap sqlmap ffuf gobuster nikto exploitdb seclists wordlists curl ca-certificates \
 && ( gunzip -f /usr/share/wordlists/rockyou.txt.gz 2>/dev/null || true ) \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

# Prefer IPv4 in getaddrinfo: host.docker.internal resolves to both IPv4 and IPv6, but the
# container has no IPv6 route, so tools that try IPv6 first (whatweb, …) would fail.
RUN printf 'precedence ::ffff:0:0/96 100\n' >> /etc/gai.conf

WORKDIR /work
# Idle entrypoint: the container stays up so the plugin can `docker exec` into it.
CMD ["sleep", "infinity"]
