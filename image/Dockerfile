FROM debian:bookworm-slim
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      device-tree-compiler cpp mtools fdisk e2fsprogs dosfstools pigz u-boot-tools \
      python3 curl git ca-certificates xz-utils zstd patch \
    && rm -rf /var/lib/apt/lists/*
