# Deploying razer_account

Notes for the ThingBD server (`147.93.152.43`, Ubuntu 24.04, nginx).

The app runs under Gunicorn on `127.0.0.1:8050` with nginx in front. It needs
rather more than a normal Django app, because the Razer login drives a real
Chromium.

---

## Layout on the server

```
/var/www/razer_account/          the git checkout
├── venv/                        virtualenv (not in git)
├── .env                         production secrets (not in git, chmod 600)
├── db.sqlite3                   owned by www-data
├── sessions/                    Razer cookie jars, owned by www-data
├── staticfiles/                 collectstatic output
└── logs/

/etc/systemd/system/razer-account.service
/var/log/razer-account-{access,error}.log
/root/.cache/ms-playwright/      Chromium, readable by www-data
```

---

## First install

```bash
cd /var/www
git clone https://github.com/Rabbi-2529/razer_account.git
cd razer_account

apt-get install -y python3-venv python3-dev build-essential
python3 -m venv venv
./venv/bin/pip install -r requirements.txt gunicorn
./venv/bin/python -m playwright install --with-deps chromium
```

Write `/var/www/razer_account/.env` from `.env.production.example`. Generate
both secrets **on the server**:

```bash
./venv/bin/python -c "from django.core.management.utils import get_random_secret_key as k; print(k())"
./venv/bin/python manage.py generate_key
```

Then:

```bash
./venv/bin/python manage.py migrate
./venv/bin/python manage.py seed_regions
./venv/bin/python manage.py collectstatic --noinput
./venv/bin/python manage.py createsuperuser
chown -R www-data:www-data sessions logs db.sqlite3 staticfiles .env
systemctl enable --now razer-account
```

---

## nginx

```nginx
server {
    server_name gssl.thingbd.com;

    client_max_body_size 10M;

    location /static/ {
        alias /var/www/razer_account/staticfiles/;
        expires 30d;
        access_log off;
    }

    location / {
        proxy_pass http://127.0.0.1:8050;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # A Razer login holds the request open while Chromium works.
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    listen 443 ssl;
    listen [::]:443 ssl;
    ssl_certificate     /etc/letsencrypt/live/gssl.thingbd.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/gssl.thingbd.com/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;
}

server {
    if ($host = gssl.thingbd.com) { return 301 https://$host$request_uri; }
    listen 80;
    listen [::]:80;
    server_name gssl.thingbd.com;
    return 404;
}
```

`proxy_read_timeout 300s` matters: a Razer login runs inline in the request
and the default 60s would cut it off mid-sign-in.

---

## Updating

```bash
cd /var/www/razer_account
git pull
./venv/bin/pip install -r requirements.txt
./venv/bin/python manage.py migrate
./venv/bin/python manage.py collectstatic --noinput
systemctl restart razer-account
```

---

## Scheduled sync

Installed and running: every 30 minutes, **as `www-data`**.

Running it as root would be a mistake — SQLite writes journal files next to
the database, and root-owned ones would lock out the Gunicorn workers.

`/usr/local/bin/razer-sync.sh`:

```bash
#!/bin/bash
APP=/var/www/razer_account
export HOME="$APP"
cd "$APP" || exit 1

echo "----- $(date '+%Y-%m-%d %H:%M:%S %Z') -----"
./venv/bin/python manage.py sync_orders --incremental 2>&1
echo "exit: $?"
```

The www-data crontab (`crontab -u www-data -e`):

```cron
*/30 * * * * /usr/local/bin/razer-sync.sh >> /var/log/razer-sync.log 2>&1
```

`--incremental` stops at the first history page with nothing new, so a run
costs one API call per account once it has caught up. Drop the flag for a
full re-import.

Watch it with:

```bash
tail -f /var/log/razer-sync.log
```

With no accounts logged in yet it just reports that each run and exits 0 —
harmless, and the first real sync starts as soon as one is logged in.

### Log rotation

`/etc/logrotate.d/razer-sync` keeps 8 weekly files. The `su root syslog`
line is required: `/var/log` is group-writable by `syslog` on Ubuntu, and
logrotate refuses to touch a file in a directory like that without being
told which user to rotate as.

```
/var/log/razer-sync.log {
    su root syslog
    weekly
    rotate 8
    compress
    delaycompress
    missingok
    notifempty
    create 644 www-data www-data
}
```

---

## Checks

```bash
systemctl status razer-account
journalctl -u razer-account -n 50 --no-pager
tail -f /var/log/razer-account-error.log
curl -I -H "Host: gssl.thingbd.com" http://127.0.0.1:8050/login/
```

**If logins fail on the server but work locally**, it is almost always
Chromium: confirm `www-data` can reach the browser cache.

```bash
sudo -u www-data PLAYWRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright \
  /var/www/razer_account/venv/bin/python -c \
  "from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=True); print('chromium ok'); b.close()"
```

---

## Backups

Everything that matters is `db.sqlite3`, `.env` and `sessions/`:

```bash
tar czf /root/razer_account-$(date +%F).tar.gz \
  -C /var/www/razer_account db.sqlite3 .env sessions
```

Losing `RAZER_ENCRYPTION_KEY` from `.env` makes every stored Razer password
unreadable, so back that file up separately and keep it.
