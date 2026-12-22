#!/usr/bin/env bash
# Puts one version of the platform live on this server.
#
#   bash deploy/deploy.sh            the newest commit on main
#   bash deploy/deploy.sh 26c03fc    that commit, which is also how to go back
#
# The old version keeps answering while the new one is built.
set -euo pipefail
cd "$(dirname "$0")/.."

# Every one of these must be set and hard to guess, because the server is public.
SECRETS=(POSTGRES_PASSWORD READONLY_DB_PASSWORD ADMIN_PASSWORD MCP_TOKEN)
# Allowed on a laptop, but not on a public server. .env.example says why.
LAPTOP_ONLY=(NVIDIA_API_KEY OPENROUTER_API_KEY LOCAL_API_KEY)
previous="" # the last version that passed every check, known once we have looked it up

# Everything is inside functions, so bash has read this whole file before `git checkout` replaces it.
main() {
    check_settings
    get_version "${1:-main}"

    say "Building"
    docker compose build || stop "The build failed. The old version is still running."

    say "Starting, and waiting until every service is healthy"
    # The gateway first, on its own: visitors notice its restart, and it is much shorter when the
    # other services do not start at the same moment.
    if ! docker compose up --detach --wait --wait-timeout 180 gateway ||
        ! docker compose up --detach --wait --wait-timeout 180 --remove-orphans; then
        show_unhealthy
        stop "Not every service became healthy. Their last log lines are above."
    fi
    # git replaced the Caddyfile, but a running Caddy still holds the old one.
    if ! docker compose exec -T caddy cat /etc/caddy/Caddyfile | cmp -s - Caddyfile; then
        docker compose restart caddy
    fi

    check_from_outside
    git tag --force live > /dev/null # remembered as the version to go back to
    docker image prune --force > /dev/null # images no version uses any more

    say "LIVE: $(git log -1 --format='%h %s') at $url"
    if [ -n "$previous" ] && [ "$previous" != "$(git rev-parse --short HEAD)" ]; then
        echo "To go back to the version before: bash deploy/deploy.sh $previous"
    fi
}

say() { printf '\n== %s\n' "$1"; }

stop() {
    printf '\nSTOPPED: %s\n' "$1"
    if [ -n "$previous" ]; then
        echo "The last version that worked: bash deploy/deploy.sh $previous"
    fi
    exit 1
}

check_settings() {
    say "Checking the settings"
    docker info > /dev/null 2>&1 ||
        stop "Docker does not answer. Run deploy/setup-vm.sh, then log out and in again."
    if [ ! -f .env ]; then
        cp .env.example .env
        chmod 600 .env
        stop "There was no .env, so I made one. Fill it in with 'nano .env', then run this again."
    fi
    chmod 600 .env # only this user may read the keys

    # Let Compose read .env, so that this script sees exactly the values the services will get.
    local settings
    settings=$(docker compose config --environment) || stop "Compose cannot read .env, see above."
    setting() { sed -n "s/^$1=//p" <<< "$settings"; }

    local name answer="" weak=()
    for name in "${LAPTOP_ONLY[@]}"; do
        [ -z "$(setting "$name")" ] || stop "$name is for your laptop only. Make it empty in .env."
    done
    for name in "${SECRETS[@]}"; do
        # Letters and digits only: two of them go into a URL, and Compose changes a value with a $.
        [[ "$(setting "$name")" =~ ^[A-Za-z0-9]{16,}$ ]] || weak+=("$name")
    done
    if [ "${#weak[@]}" -gt 0 ]; then
        echo "Empty, shorter than 16 characters, or not only letters and digits: ${weak[*]}"
        read -r -p "Write new random values for these into .env? [y/N] " answer || true
        [ "$answer" = y ] || stop "Set them in .env, or answer y next time."
        for name in "${weak[@]}"; do
            sed -i -E "/^#? *$name=/d" .env
            printf '\n%s=%s\n' "$name" "$(openssl rand -hex 16)" >> .env
        done
        echo "Written. To read them: nano .env"
    fi

    [ -n "$(setting SITE_ADDRESS)" ] ||
        stop "SITE_ADDRESS is empty in .env. Set it to the server's DNS name."
    url="https://$(setting SITE_ADDRESS)"
    if [ -z "$(setting GROQ_API_KEY)" ] || [ -z "$(setting GEMINI_API_KEY)" ]; then
        echo "WARNING: without both GROQ_API_KEY and GEMINI_API_KEY there is nobody to fall back to."
    fi
}

get_version() {
    say "Getting version $1"
    previous=$(git rev-parse --short --verify --quiet refs/tags/live || true)
    [ -z "$(git status --porcelain)" ] ||
        stop "Files were changed on this server. See 'git status', undo with 'git checkout .'"
    git fetch --quiet origin || stop "GitHub does not answer."
    local commit
    commit=$(git rev-parse --verify --quiet "origin/$1^{commit}" ||
        git rev-parse --verify --quiet "$1^{commit}") ||
        stop "There is no branch or commit called $1."
    git checkout --quiet --detach "$commit"
    git log -1 --format='%h %s'
}

show_unhealthy() {
    local service state health
    docker compose ps --all --format '{{.Service}} {{.State}} {{.Health}}' |
        while read -r service state health; do
            if [ "$state $health" != "running healthy" ]; then
                printf '\n-- %s is %s %s\n' "$service" "$state" "$health"
                docker compose logs --no-log-prefix --tail 15 "$service" < /dev/null
            fi
        done
}

# The way a visitor comes in: DNS name, Azure's firewall, certificate, Caddy, gateway.
check_from_outside() {
    say "Checking $url"
    # The very first time, Caddy needs up to a minute to get its certificate.
    local error
    if ! error=$(curl --fail --silent --show-error --output /dev/null --max-time 10 \
        --retry 20 --retry-delay 5 --retry-max-time 120 --retry-all-errors "$url/healthz" 2>&1); then
        grep '^curl:' <<< "$error" | tail -n 1 # every try adds a line, the last one is enough
        docker compose logs --no-log-prefix --since 15m caddy | grep '"level":"error"' | tail -n 3 || true
        stop "Every service is healthy, but $url does not answer. Is SITE_ADDRESS exactly the DNS \
name from the portal, and are ports 80 and 443 open there? If Caddy had errors, they are above."
    fi
    if [ -f scripts/smoke.sh ]; then
        bash scripts/smoke.sh "$url" || stop "The smoke test failed. The new version is running."
    else
        echo "scripts/smoke.sh does not exist yet, so only /healthz was checked."
    fi
}

main "$@"
exit
