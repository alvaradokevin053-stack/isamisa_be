#!/usr/bin/env bash
# Copia de la base de datos y de las evidencias en ./backups. Pensado para cron, por ejemplo:
#   0 4 * * * $HOME/isamisa/isamisa_be/scripts/backup.sh >> $HOME/isamisa/isamisa_be/backups/backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."

keep=$(grep -E '^BACKUP_KEEP_DAYS=' .env | cut -d= -f2- || true)
keep=${keep:-14}
stamp=$(date +%F-%H%M)
mkdir -p backups

docker compose exec -T mysql sh -c \
  'exec mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers "$MYSQL_DATABASE"' \
  | gzip > "backups/db-$stamp.sql.gz"

docker run --rm -v isamisa_audit-uploads:/data:ro alpine:3 \
  tar czf - -C /data . > "backups/audit-uploads-$stamp.tar.gz"

# Fotos de catálogo (ya no van dentro de la base). Los JPEG casi no comprimen: gzip -1 basta.
docker run --rm -v isamisa_product-photos:/data:ro alpine:3 \
  sh -c 'tar cf - -C /data . | gzip -1' > "backups/product-photos-$stamp.tar.gz"

find backups -name '*.gz' -mtime +"$keep" -delete
echo "$(date '+%F %T') copia lista: db-$stamp.sql.gz, audit-uploads-$stamp.tar.gz, product-photos-$stamp.tar.gz"
