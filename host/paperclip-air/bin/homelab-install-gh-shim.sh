#!/bin/sh
# Install the gh shim that gives Paperclip's native-runner agent runs their
# GitHub login. Idempotent; run as the paperclip user with sudo available.
#
# Why this exists (GUL-3091): Paperclip 2026.1207.0 runs paperclip_runner agents
# through ACPX and gives every run a private, throwaway HOME
# (/private/tmp/paperclip-acpx-*/…/home). gh then cannot see ~/.config/gh and
# every `gh pr …` dies with "To get started with GitHub CLI, please run: gh auth
# login". The ACPX sandbox keeps PATH out of all host environment (it is the one
# channel it forwards), so the fix is a gh wrapper on PATH that pins
# GH_CONFIG_DIR to the host config. It copies no token, and steps aside when a
# run already has GH_CONFIG_DIR, GH_TOKEN or GITHUB_TOKEN.
#
# Both PATH shapes are covered: ~/.local/bin (Paperclip's controller PATH) and
# /usr/local/bin (a login shell rebuilding PATH from /etc/paths).
set -eu

SHIM="${SHIM:-$HOME/.local/bin/gh}"
PUBLIC_LINK="${PUBLIC_LINK:-/usr/local/bin/gh}"
REAL_GH="${REAL_GH:-/opt/homebrew/bin/gh}"

[ -x "$REAL_GH" ] || { echo "no gh at $REAL_GH" >&2; exit 1; }

mkdir -p "$(dirname "$SHIM")"
cat > "$SHIM" <<EOF
#!/bin/sh
# Paperclip native-runner runs get a private HOME, so gh cannot find the host
# login. PATH is the one env channel the ACPX sandbox keeps; pin GH_CONFIG_DIR.
# Installed by host/paperclip-air/bin/homelab-install-gh-shim.sh (GUL-3091).
if [ "\$(id -un)" = "paperclip" ] \\
   && [ -z "\${GH_CONFIG_DIR:-}" ] && [ -z "\${GH_TOKEN:-}" ] && [ -z "\${GITHUB_TOKEN:-}" ]; then
    GH_CONFIG_DIR=/Users/paperclip/.config/gh
    export GH_CONFIG_DIR
fi
exec $REAL_GH "\$@"
EOF
chmod 755 "$SHIM"

# Login shells take PATH from /etc/paths, which has /usr/local/bin and not
# ~/.local/bin. The link must stay readable and executable by paperclip.
if [ -w "$(dirname "$PUBLIC_LINK")" ]; then
    ln -sfn "$SHIM" "$PUBLIC_LINK"
else
    sudo -n ln -sfn "$SHIM" "$PUBLIC_LINK"
    sudo -n chmod -h 755 "$PUBLIC_LINK"
fi

echo "gh shim: $SHIM -> $REAL_GH, linked at $PUBLIC_LINK"
env -i HOME=/tmp/gh-shim-probe PATH=/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin \
    "$SHIM" auth status 2>&1 | head -3
