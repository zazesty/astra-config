# ~/.bashrc: executed by bash(1) for non-login shells.

# Note: PS1 is set in /etc/profile, and the default umask is defined
# in /etc/login.defs. You should not need this unless you want different
# defaults for root.
# PS1='${debian_chroot:+($debian_chroot)}\h:\w\$ '
# umask 022

# You may uncomment the following lines if you want `ls' to be colorized:
# export LS_OPTIONS='--color=auto'
# eval "$(dircolors)"
# alias ls='ls $LS_OPTIONS'
# alias ll='ls $LS_OPTIONS -l'
# alias l='ls $LS_OPTIONS -lA'
#
# Some more alias to avoid making mistakes:
# alias rm='rm -i'
# alias cp='cp -i'
# alias mv='mv -i'
export PATH="$HOME/.local/bin:$PATH"

export NVM_DIR="$HOME/.nvm"
[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"  # This loads nvm
[ -s "$NVM_DIR/bash_completion" ] && \. "$NVM_DIR/bash_completion"  # This loads nvm bash_completion

# grok-mcp uncommitted-work reminder (interactive shells only)
case $- in
  *i*) /root/astra-config/scripts/warn-uncommitted.sh ;;
esac


# Grok Build custom model reads GEMINI_API_KEY from the process environment.
# The value already lives in /etc/grok-mcp.env; export only that one name.
if [ -z "${GEMINI_API_KEY:-}" ] && [ -r /etc/grok-mcp.env ]; then
  GEMINI_API_KEY=$(awk -F= '/^GEMINI_API_KEY=/{print substr($0, index($0,"=")+1); exit}' /etc/grok-mcp.env)
  GEMINI_API_KEY=${GEMINI_API_KEY#\"}
  GEMINI_API_KEY=${GEMINI_API_KEY%\"}
  GEMINI_API_KEY=${GEMINI_API_KEY#\'}
  GEMINI_API_KEY=${GEMINI_API_KEY%\'}
  export GEMINI_API_KEY
fi

if [ -z "${OPENROUTER_API_KEY:-}" ] && [ -r /etc/grok-mcp.env ]; then
  OPENROUTER_API_KEY=$(awk -F= '/^OPENROUTER_API_KEY=/{print substr($0, index($0,"=")+1); exit}' /etc/grok-mcp.env)
  OPENROUTER_API_KEY=${OPENROUTER_API_KEY#\"}
  OPENROUTER_API_KEY=${OPENROUTER_API_KEY%\"}
  OPENROUTER_API_KEY=${OPENROUTER_API_KEY#\'}
  OPENROUTER_API_KEY=${OPENROUTER_API_KEY%\'}
  export OPENROUTER_API_KEY
fi


# Route Antigravity CLI (agy) Gemini API calls through the local proxy so
# usageMetadata (including thoughtsTokenCount) is logged locally.
export GOOGLE_GEMINI_BASE_URL="http://127.0.0.1:8791"

# agy on root defaults to AI Pro OAuth; use `agy-gcp` to load ~/.config/agy-vertex.env (Vertex ADC).

# Allow root claude --dangerously-skip-permissions
[ "$(id -u)" -eq 0 ] && export IS_SANDBOX=1

# Added by Antigravity CLI installer
export PATH="/root/.local/bin:$PATH"


# >>> grok installer >>>
export PATH="$HOME/.grok/bin:$PATH"
[[ -r "$HOME/.grok/completions/bash/grok.bash" ]] && source "$HOME/.grok/completions/bash/grok.bash"
# <<< grok installer <<<

# Route interactive agent launches through their global entry points.
case $- in
  *i*)
    grok() { /usr/local/bin/grok "$@"; }
    claude() { /usr/local/bin/claude "$@"; }
    agy() { /usr/local/bin/agy "$@"; }
    agy-gcp() { /usr/local/bin/agy-gcp "$@"; }
    antigravity() { /usr/local/bin/antigravity "$@"; }
    ;;
esac
