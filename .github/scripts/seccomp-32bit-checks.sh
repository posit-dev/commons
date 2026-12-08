#!/bin/sh
# The checks of the seccomp-32bit CI leg, run by a 32-bit interpreter on a
# 64-bit kernel: in a container on a host CPU that runs 32-bit code, or in an
# emulated machine on one that does not. Run from pkg-py with pytest
# importable. Usage: seccomp-32bit-checks.sh <arch>
set -eu
arch=$1

# needs_seccomp skips the live tests when arch detection or the filter
# install fails, and a leg where all ten skip has tested nothing. Fail first
# instead.
echo "== Refuse to pass on a skip"
python -c "
import sys
sys.path.insert(0, 'src/commons/_execution/_runtime')
import _seccomp
arch = _seccomp.current_arch()
assert arch is not None and arch.name == '$arch', arch
assert _seccomp.seccomp_available(), 'a filter does not install here'
print(f'{arch.name}: a filter installs')
"

# The pair the worker engages on a host with Landlock. The suite below covers
# seccomp alone, and the Landlock tests import commons. Run once under each
# personality: setarch linux32 reports the 32-bit machine name a native
# 32-bit host does, so a gate that trusts uname fails there instead of
# passing on the host's name.
echo "== Engage Landlock and seccomp together"
script="
import sys
sys.path.insert(0, 'src/commons/_execution/_runtime')
import _landlock, _seccomp
abi = _landlock.engage(['/'], ['/tmp'])
assert abi is not None, 'Landlock is not available here'
_seccomp.engage(network='none')
open('/tmp/inside', 'w').close()
try:
    open('/work/outside', 'w').close()
except PermissionError:
    print(f'Landlock ABI {abi} and seccomp engaged')
else:
    sys.exit('a write outside the write root went through')
"
python -c "$script"
setarch linux32 python -c "$script"

# --noconftest: the suite-wide conftest imports commons, whose dependencies
# publish no 32-bit wheels; the seccomp file uses none of its fixtures.
# No setarch: the process keeps the kernel's 64-bit uname personality, and
# arch detection has to find the 32-bit table from the interpreter's binary
# regardless.
echo "== Run the seccomp suite under a 32-bit personality"
python -m pytest -p no:cacheprovider --noconftest -rs tests/test_execution_seccomp.py
