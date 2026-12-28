# Despliegue de G.I. ISAMISA en producción

Funciona en cualquier servidor Linux con Docker Engine, Docker Compose v2 y el Caddy compartido en `/opt/caddy` (red Docker externa `caddy`).

- `isamisa_be` (`~/isamisa/isamisa_be`): API FastAPI (alias `isamisa-api:8000`), MySQL 8.4 y volúmenes `isamisa_audit-uploads` (evidencias), `isamisa_rq-uploads` (adjuntos RQ) e `isamisa_product-photos` (fotos de catálogo).
- `isamisa_fe` (`~/isamisa/isamisa_fe`): SPA React servido con Nginx (alias `isamisa-web:8080`) y sitio `/opt/caddy/sites/isamisa.caddy`.

## 1. Variables de entorno en el servidor

- **Backend:** crea `~/isamisa/isamisa_be/.env` (`chmod 600`) a partir de `.env.prod.example` y completa `PUBLIC_URL`, `MYSQL_PASSWORD`, `MYSQL_ROOT_PASSWORD` e `INITIAL_ADMIN_PASSWORD` (16 a 128 caracteres para base nueva).
- **Frontend:** crea `~/isamisa/isamisa_fe/.env` (`chmod 600`) a partir de `isamisa_fe/.env.example` y completa `SITE_ADDRESS` (tu dominio o `isamisa.<ip-con-guiones>.sslip.io`).

## 2. Environment `production` en GitHub

En ambos repositorios (`isamisa_be` e `isamisa_fe`), entra en *Settings → Environments → New environment* con nombre `production` y restringido a la rama `prod`:

| Tipo | Nombre | Valor |
| --- | --- | --- |
| Secret | `SSH_HOST` | IP pública o hostname del servidor |
| Secret | `SSH_USER` | Usuario SSH del servidor (p. ej. `ubuntu`) |
| Secret | `SSH_PRIVATE_KEY` | Clave privada SSH autorizada en el servidor |

Opcionales: `SSH_PORT` (`22`) y `DEPLOY_PATH` (`isamisa/isamisa_be` en BE, `isamisa/isamisa_fe` en FE).

## 3. Primer despliegue

1. Publica la rama `prod` en `isamisa_be` (levanta MySQL y la API; SQLAlchemy crea las tablas y el usuario `ADMIN` automáticamente).
2. Publica la rama `prod` en `isamisa_fe` (levanta la web, publica `/opt/caddy/sites/isamisa.caddy` y recarga Caddy).
3. Verifica `https://<sitio>/api/health` y entra con usuario `ADMIN` y la contraseña de `INITIAL_ADMIN_PASSWORD`. El sistema pedirá cambiarla en el primer acceso.

## 4. Copias de seguridad

En `crontab -e` del servidor:

```cron
0 4 * * * $HOME/isamisa/isamisa_be/scripts/backup.sh >> $HOME/isamisa/isamisa_be/backups/backup.log 2>&1
```

## 5. Fotos de catálogo fuera de MySQL (una sola vez)

Desde esta versión las fotos de catálogo se guardan como archivos en el volumen `isamisa_product-photos` y la tabla `product_photos` solo guarda su ruta (`stored_path`). Las fotos antiguas siguen viéndose desde la base hasta moverlas:

1. Haz una copia: `scripts/backup.sh`.
2. Revisa cuántas fotos faltan (no cambia nada): `docker compose exec api python -m app.migrate_product_photos`
3. Muévelas (se puede con la API en marcha y repetir sin riesgo): `docker compose exec api python -m app.migrate_product_photos --apply`
4. Para que MySQL devuelva el espacio al disco, en un horario de poco uso: `docker compose exec api python -m app.migrate_product_photos --optimize --apply`

La columna `image` queda vacía y se eliminará más adelante, cuando las fotos pasen a un bucket (OVH Object Storage o S3): ver `app/file_storage.py`.
