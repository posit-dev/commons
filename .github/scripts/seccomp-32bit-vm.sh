#!/bin/sh
# Runs seccomp-32bit-checks.sh in an emulated arm64 machine, for a host whose
# CPU cannot run 32-bit ARM code. QEMU's user-mode emulation would translate
# the 32-bit syscalls before the kernel saw them; a whole emulated machine
# runs a real arm64 kernel, so the checks meet its 32-bit syscall ABI as they
# do on a host that runs the code natively.
#
# Usage: seccomp-32bit-vm.sh <platform> <arch> <pytest-site>
# Needs qemu-system-arm, cpio, curl, and docker. Run from the repository root.
set -eu
platform=$1
arch=$2
pytest_site=$3
work=$(mktemp -d)

# Debian's current arm64 kernel. It builds in the PL011 serial console,
# seccomp, Landlock, and 32-bit compat support, so the machine needs no
# modules.
base=https://deb.debian.org/debian
curl -fsSL "$base/dists/stable/main/binary-arm64/Packages.xz" | xz -d > "$work/Packages"
deb=$(awk '
  /^Package: linux-image-[0-9][^-]*-arm64$/ { want = 1 }
  /^$/ { want = 0 }
  want && /^Filename:/ { print $2 }
' "$work/Packages" | sort -V | tail -1)
echo "kernel: $deb"
curl -fsSL -o "$work/kernel.deb" "$base/$deb"
dpkg-deb -x "$work/kernel.deb" "$work/kernel"
kernel=$(ls "$work"/kernel/boot/vmlinuz-*)

# The image's files, unpacked without running any of them, plus pytest and
# the repository, packed as the initramfs the machine runs from.
root="$work/root"
mkdir "$root"
id=$(docker create --platform "$platform" python:3.13-slim)
docker export "$id" | sudo tar -x -C "$root"
docker rm "$id" > /dev/null
sudo mkdir -p "$root/opt" "$root/work"
sudo cp -a "$pytest_site" "$root/opt/pytest-site"
sudo cp -a pkg-py .github "$root/work/"
sudo install -m 0755 .github/scripts/seccomp-32bit-vm-init "$root/init"
echo "$arch" | sudo tee "$root/arch" > /dev/null
# docker export writes /dev/console as an empty file; the kernel needs the
# device to give PID 1 its output.
sudo rm -f "$root/dev/console"
sudo mknod -m 600 "$root/dev/console" c 5 1
(cd "$root" && sudo find . | sudo cpio -o -H newc -R 0:0 --quiet) > "$work/root.cpio"

# cortex-a57 runs 32-bit code at EL0, so the 64-bit kernel runs the 32-bit
# interpreter through its compat syscall ABI.
timeout 15m qemu-system-aarch64 \
  -M virt -cpu cortex-a57 -smp 4 -m 2048 \
  -kernel "$kernel" -initrd "$work/root.cpio" \
  -append "console=ttyAMA0 rdinit=/init panic=-1 quiet" \
  -nic none -nographic -no-reboot | tee "$work/console.log"
grep -q 'seccomp-32bit-checks exit status: 0' "$work/console.log"
