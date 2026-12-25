#!/bin/bash
set -e  # Exit on error

# Compose + deliver one digest cadence (Phase 2, #235). Compose snapshots
# matches into pending DigestSend rows; send renders and delivers them.
# No LLM step and nothing async, so the two run back-to-back.
#
# Prod safety before Phase 4: send_digest_batches refuses the SMTP
# transport outside DEBUG (and exits quietly when there's nothing to
# send), so this can sit in the prod crontab now without emailing anyone.
CADENCE="${1:?usage: compose_and_send_digests.sh weekly|daily}"

python manage.py compose_digests --cadence "$CADENCE"
python manage.py send_digest_batches
