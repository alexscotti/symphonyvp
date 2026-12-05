# The kernel build container (src/kernel/build, src/tonemap/build): Debian's
# clang/LLVM 16 (CoreELEC uses Android's clang 17.0.2; see src/kernel/README).
FROM debian:bookworm-slim
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
    clang-16 lld-16 llvm-16 make bc bison flex libssl-dev libelf-dev python3 perl curl ca-certificates \
    kmod xz-utils cpio file lzop patch \
    && rm -rf /var/lib/apt/lists/*
ENV PATH=/usr/lib/llvm-16/bin:$PATH
