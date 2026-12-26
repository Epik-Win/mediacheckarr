#!/bin/sh
# Install as a Sonarr/Radarr Custom Script for On Import and On Upgrade.
# The combined mediacheckarr container polls the shared queue directories.

Q=/config/mediacheck-queue
ev="${sonarr_eventtype:-${radarr_eventtype:-}}"
path="${sonarr_episodefile_path:-${radarr_moviefile_path:-}}"

case "$ev" in
    Test)
        mkdir -p "$Q" && [ -w "$Q" ] || { echo "can't write to $Q" >&2; exit 1; }
        echo "mediacheck hook OK"; exit 0 ;;
    Download) ;;
    *) exit 0 ;;
esac

case "$path" in
    *.[mM][kK][vV]|*.[mM][pP]4|*.[mM]4[vV]|*.[mM][oO][vV]) ;;
    *.[aA][vV][iI]|*.[tT][sS]|*.[mM]2[tT][sS]|*.[wW][mM][vV]) ;;
    *) exit 0 ;;
esac

# One "key=value" line per field: a value never brings a line break with it,
# so it can't add a field of its own to the job.
field() { printf '%s=%s\n' "$1" "$(printf '%s' "$2" | tr -d '\r\n')"; }

mkdir -p "$Q"
job="$(date +%s)-$$.job"
{
    field app "${sonarr_eventtype:+sonarr}${radarr_eventtype:+radarr}"
    field path "$path"
    field upgrade "${sonarr_isupgrade:-${radarr_isupgrade:-False}}"
    field download_id "${sonarr_download_id:-${radarr_download_id:-}}"
    field release "${sonarr_episodefile_scenename:-${radarr_moviefile_scenename:-}}"
} > "/config/.mediacheck-$job" && mv "/config/.mediacheck-$job" "$Q/$job"
