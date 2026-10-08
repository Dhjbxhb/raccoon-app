# Raccoon App — Production Deployment (as actually configured)

This describes the real, live deployment on Hostinger VPS `72.60.68.161`, serving `raccoon.com.co`. For day-to-day operations (backups, restore, troubleshooting), see `OPERATIONS.md`.

## Server
- Hostinger VPS, Ubuntu 24.04.3 LTS, 2 vCPU, 7.8 GB RAM, 96 GB disk
- Node.js v20.20.2, Python 3.12, Nginx, PM2, Certbot, Coturn

## Code Location
- App root: `/root/raccoon` (Git clone of `github.com/Dhjbxhb/raccoon-app`, via a read-only deploy key)
- Deployed frontend static build: `/var/www/raccoon`

## Environment Variables

### Backend (`/root/raccoon/backend/.env`)
```
JWT_SECRET_KEY=<random secret>
CORS_ORIGINS=*
MONGO_URL=<MongoDB Atlas connection string>
DB_NAME=raccoon_app
STRIPE_SECRET_KEY=<Stripe key — currently test/placeholder>
STRIPE_WEBHOOK_SECRET=<Stripe webhook secret — not yet set>
EMERGENT_LLM_KEY=<optional, AI moderation — currently non-functional, see note below>
TURN_SECRET=<shared secret for Coturn time-limited credentials>
TURN_SERVER_HOST=72.60.68.161
```

### Frontend (`/root/raccoon/frontend/.env`)
```
REACT_APP_BACKEND_URL=https://raccoon.com.co
REACT_APP_FIREBASE_API_KEY=<Firebase config>
REACT_APP_FIREBASE_AUTH_DOMAIN=raccoon-app-28508.firebaseapp.com
REACT_APP_FIREBASE_PROJECT_ID=raccoon-app-28508
REACT_APP_FIREBASE_STORAGE_BUCKET=raccoon-app-28508.firebasestorage.app
REACT_APP_FIREBASE_MESSAGING_SENDER_ID=468381925496
REACT_APP_FIREBASE_APP_ID=<Firebase app id>
REACT_APP_FIREBASE_MEASUREMENT_ID=<Firebase measurement id>
```

Neither `.env` file is committed to Git — they live only on the server. See `OPERATIONS.md` for what each value means and where it comes from.

## Build & Run

### Backend — runs via PM2, not systemd/gunicorn
```bash
cd /root/raccoon/backend
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

pm2 start "venv/bin/python -m uvicorn server:app --host 0.0.0.0 --port 8000" --name raccoon-backend
pm2 save
pm2 startup   # enables auto-start on VPS reboot
```
PM2 process name: `raccoon-backend`. Restart with `pm2 restart raccoon-backend --update-env` after any `.env` or code change.

### Frontend — static production build, served by Nginx (no dev server, no PM2 process for it)
```bash
cd /root/raccoon/frontend
yarn install
yarn build
rsync -a --delete build/ /var/www/raccoon/
chown -R www-data:www-data /var/www/raccoon
```
The build is deployed to `/var/www/raccoon` rather than under `/root` because Nginx runs as `www-data`, which cannot traverse the `/root` directory (`drwx------` permissions) — this was deliberately chosen instead of loosening `/root`'s permissions.

## Nginx Configuration (actual, at `/etc/nginx/sites-available/raccoon`)
```nginx
server {
    server_name raccoon.com.co www.raccoon.com.co;

    root /var/www/raccoon;
    index index.html;

    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_cache_bypass $http_upgrade;
        proxy_read_timeout 86400;
    }

    location / {
        try_files $uri /index.html;
    }

    listen 443 ssl; # managed by Certbot
    ssl_certificate /etc/letsencrypt/live/raccoon.com.co/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/raccoon.com.co/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;
}
server {
    if ($host = www.raccoon.com.co) { return 301 https://$host$request_uri; }
    if ($host = raccoon.com.co) { return 301 https://$host$request_uri; }
    listen 80;
    server_name raccoon.com.co www.raccoon.com.co;
    return 404;
}
```
Note: `/api/` proxies to the backend directly, with one shared `location /` doing SPA fallback (`try_files ... /index.html`) — Socket.IO traffic goes through `/api/socket.io/`, already covered by the `/api/` block.

## TURN Server (Coturn) — implemented, not just recommended
Self-hosted on the same VPS. Config at `/etc/turnserver.conf`, running on port 3478 (UDP + TCP).

Uses **time-limited credentials** (not a static password): the backend exposes `GET /api/turn-credentials`, which generates a fresh HMAC-signed username/password pair valid for 1 hour, using `TURN_SECRET`. The frontend (`webrtcConfig.js` / `useWebRTC.js`) fetches these automatically before starting a call — nothing permanent is exposed in the browser.

```bash
systemctl status coturn
systemctl enable coturn   # already enabled, starts on VPS reboot
```

## SSL
Managed by Certbot / Let's Encrypt, auto-renewal via systemd timer. Check status:
```bash
certbot certificates
```
**Known failure mode:** if the domain's DNS ever stops pointing to this VPS (e.g., nameservers changed, as happened once already), Certbot's renewal will silently fail on each attempt since it can't verify domain ownership — and the cert will eventually expire without obvious warning. Worth checking `certbot certificates` periodically (see `OPERATIONS.md`).

## Known Limitations / Not Yet Production-Hardened
- `CORS_ORIGINS` is currently set to `*` (allow all) — should be narrowed to `https://raccoon.com.co` before wider public launch.
- `STRIPE_SECRET_KEY` is a test/placeholder key — real payments are not yet live (intentionally postponed).
- AI-based chat moderation (`EMERGENT_LLM_KEY` / `emergentintegrations` package) is present in the code but non-functional — the package isn't available outside the original Emergent platform. It fails safely (rule-based moderation still works), but AI moderation itself does nothing right now.
- No automated database backups are configured yet (MongoDB Atlas free tier doesn't include them by default) — see `OPERATIONS.md` for manual backup steps.
