# Despliegue de G.I. ISAMISA en producción

Funciona en cualquier servidor Linux con Docker Engine, Docker Compose v2 y el Caddy compartido en `/opt/caddy` (red Docker externa `caddy`).

- `isamisa_be` (`~/isamisa/isamisa_be`): API FastAPI (alias `isamisa-api:8000`), MySQL 8.4 y volumen `isamisa_audit-uploads`.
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
