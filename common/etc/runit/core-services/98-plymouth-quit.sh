# Quit the initramfs splash before runsv starts display managers that do not stop it.
if [ -x /usr/bin/plymouth ] && plymouth --ping >/dev/null 2>&1; then
    plymouth --quit --wait >/dev/null 2>&1 || true
fi
