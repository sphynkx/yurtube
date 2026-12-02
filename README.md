[YurTube](https://yurtube.sphynkx.org.ua/) is a self‑hosted video hosting engine written in Python and built on FastAPI, PostgreSQL, CouchBase, Redis+Celery, Manticore, ffmpeg etc. UX is inspired by [Youtube service](https://www.youtube.com/) and [ClipBucket engine](https://github.com/sphynkx/clipbucket-v5), with a modular design that runs cleanly on a single host or scales out by moving services to external nodes via configuration.

Highlights
* Accounts and authentication: local sign‑in and SSO (Google, X)
* Two video players: a custom YouTube‑style player and a simple HTML5 player
* Uploading and editing videos with automatic thumbnails, animated previews
* Sprites generation
* Generation and display captions
* Generation and display captions translations
* Watch and embed videos
* Search by two search engines
* Comments with like/dislike and persistent user votes
* Channels and subscriptions, user avatars, responsive UI


Application is WIP now. Available base functional:
* Register and authentication - local and SSO (Gmail, X)
* Two video players - custom (fully inspired by Youtube's one) and simple standard.
* View and embed videos
* Upload and edit videos:
  * generation of animated previews
  * Sprites generation (by [separate microservice](https://github.com/sphynkx/ytsprites))
  * Captions generation (by [separate microservice](https://github.com/sphynkx/ytcms))
  * Converting to other video/audio formats (by [separate microservice](https://github.com/sphynkx/ytconvert))
* Translate captions on much of languages (by [separate microservice](https://github.com/sphynkx/yttrans))
* AI-chat about current video (like "Ask Question" button in Youtube). Custom implementation. Local models and external services
* Two Search engines ([Manticore](https://manticoresearch.com/) and Postgres FTS)
* Comments by [separate microservice](https://github.com/sphynkx/ytcomments)
* Notifications system
* Unified extendable storage system (by [separate microservice](https://github.com/sphynkx/ytstorage))
* Admin panel for monitor and manage all YurTube app family (by [separate microservice](https://github.com/sphynkx/ytadmin)).

Design notes
* Modular by default: swap or externalize services through config without code changes
* Scales from a single instance to multi‑server deployments as your load grows


# Base install and config
For a minimal version with limited functionality need to install the main app and [ytstorage](https://github.com/sphynkx/ytstorage) service. Other services are optional. Below is list of all services (they have separate repositories):
* [ytcms](https://github.com/sphynkx/ytcms) - service for captions generation
* [ytconvert](https://github.com/sphynkx/ytconvert) - service for video conversions
* [yttrans](https://github.com/sphynkx/yttrans) - service for captions translations
* [ytcomments](https://github.com/sphynkx/ytcomments) - service for comments
* [ytsprites](https://github.com/sphynkx/ytsprites) - service for WebVTT sprites generation
* [ytstorage](https://github.com/sphynkx/ytstorage) - service for external storage systems
* [ytadmin](https://github.com/sphynkx/ytadmin) - admin panel as external service

These could be installed and configured separately. About this see below in the appropriate sections.

__Note__: This installation is designed for the Fedora distribution, but with appropriate modifications, it can be used on other distributions as well. However, some issues have been noted, such as the fact that FFMpeg is supplied in a stripped-down form in Debian-based distributions and requires a special build. This issue primarily affects external services and can be resolved through dockerization.


## Download and install app
```bash
cd /var/www
git clone https://github.com/sphynkx/yurtube
cd yurtube
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r install/requirements.txt
deactivate
chmod a+x run.sh
```


## Install ffmpeg
```bash
sudo dnf install -y ffmpeg
```

If not found, enable RPM Fusion (free + nonfree), then install:
```bash
sudo dnf install -y https://download1.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm  -E %fedora).noarch.rpm https://download1.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-$(rpm -E %fedora).noarch.rpm
```

Optionaly - swap ffmpeg-free to full ffmpeg if your system has ffmpeg-free preinstalled
```bash
sudo dnf -y swap ffmpeg-free ffmpeg --allowerasing
```

Install `ffmpeg` (`ffprobe` comes with the same package)
```bash
sudo dnf install -y ffmpeg
```

Verify:
```bash
which ffmpeg && ffmpeg -version
which ffprobe && ffprobe -version
```


## Create and configure DB (Postgres)

Find and configure `pg_hba.conf`. Add entries for the app database and user (defaults):

```bash
# YurTube app
local   yt_db           yt_user                   scram-sha-256
host    yt_db           yt_user   127.0.0.1/32   scram-sha-256
host    yt_db           yt_user   ::1/128        scram-sha-256
```

Reload PostgreSQL config:
```bash
sudo -u postgres psql -c "SELECT pg_reload_conf();"
```

Create role and database. Replace SECRET with `yt_user`'s password:
```bash
sudo -u postgres psql -v db_pass='SECRET' -f install/prep.sql
```
Set user password for DB user (replace "SECRET" with actual password):
```bash
export PGPASSWORD='SECRET'
```

Apply schema creation and seed data (initial categories/tags):
```bash
psql -U yt_user -h 127.0.0.1 -d yt_db -f install/schema.sql
psql -U yt_user -h 127.0.0.1 -d yt_db -f install/seed.sql
```


## Notifications (Redis + Celery)
```bash
dnf install redis && systemctl enable --now redis
cp install/yurtube-celery-notifications.service /etc/systemd/system
cp install/yurtube-celery-notifications-beat.service /etc/systemd/system

sudo systemctl daemon-reload
sudo systemctl enable --now yurtube-celery-notifications.service yurtube-celery-notifications-beat.service
```
Check:
```bash
redis-cli ping
```
Expect: `PONG`

Also see `config/notifications_cfg.py` - it consists default params for localhost. You may redefine them in `.env`.


## Configure application .env
Copy sample:
```bash
cp install/.env-sample .env
```
 and edit params/secrets:
```conf
DATABASE_URL=postgresql://yt_user:SECRET@127.0.0.1:5432/yt_db
SECRET_KEY=replace-with-strong-secret
SESSION_COOKIE_SECURE=true
```


## Create admin account
```bash
./run.sh bootstrap-admin
```
Enter username, email, password for admin-user.


## SSO configuration
Go to [Google Cloud Console](https://console.cloud.google.com/), create new Web-app, config it, get secrets, set them to `.env` also.

Go to [Twitter Dev Portal](https://developer.x.com/en/portal/petition/essential/basic-info), create new Web-app, config it, get secrets, set them to `.env` also.


## Search engines
Application supports two search engines. You may configure both of them and switch via `.env` parameter. Default is Postgres FTS.

At first:
```bash
sudo dnf install hunspell-ru hunspell-en postgresql-contrib postgresql-devel
install/dicts_prep.sh
```


### Postgres FTS
Apply schemas:
```bash
psql -U yt_user -h 127.0.0.1 -d yt_db -f install/postgres/ddl/videos_fts.sql
psql -U yt_user -h 127.0.0.1 -d yt_db -f install/postgres/ddl/fts_config.sql
psql -U yt_user -h 127.0.0.1 -d yt_db -f install/postgres/ddl/videos_norm_fts.sql
psql -U yt_user -h 127.0.0.1 -d yt_db -f install/postgres/ddl/videos_fuzzy_norm.sql
```
or via single script:
```bash
install/postgres/apply_db_schema.sh
```

In the `.env` set `SEARCH_BACKEND` to "postgres". Restart app.


### Manticore Search
For Fedora distribution:
```bash
sudo rpm --import https://repo.manticoresearch.com/GPG-KEY-manticore
sudo dnf install https://repo.manticoresearch.com/manticore-repo.noarch.rpm
```
Edit `/etc/yum.repos.d/manticore.repo` - replace "$releasever" to "9". Install packages:
```bash
sudo dnf install manticore
```

Switch app to Manticore engine: in the `.env` set `SEARCH_BACKEND` to "manticore".

Create tables and check them:
```bash
mysql -h 127.0.0.1 -P 9306 -e "SOURCE install/manticore/ddl/videos_rt.sql"
mysql -h 127.0.0.1 -P 9306 -e "SOURCE install/manticore/ddl/subtitles_rt.sql"
mysql -h 127.0.0.1 -P 9306 -e "SHOW TABLES"
curl -s 'http://127.0.0.1:9308/sql?mode=raw&query=SHOW%20TABLES'
```
Next check. Edit some video - do some modification in Meta section (for example Description) and save. Next run 
```bash
mysql -h 127.0.0.1 -P 9306 -e "SELECT video_id,title,status FROM videos_rt WHERE video_id='XXXXXXXXXXXX'"
```
where "XXXXXXXXXXXX" is ID of edited video. You could get record about modified video.

To force reindex search DB use script `install/manticore/reindex_all.py`:
```bash
source ../../.venv/bin/activate
python3 reindex_all.py
deactivate
```

### Storage system (external)
This service is required to install. You may install it both same server and separate one. App uses storage abstraction layer and all filesystem operations perform via this service. 

The service allows you to set up various storage configurations - a local folder or S3 storage. See details in [ytstorage repository](https://github.com/sphynkx/ytstorage).

After install need to configure ytstorage params:
- `YTSTORAGE_GRPC_ADDRESS` - remote host and port
- `YTSTORAGE_GRPC_TLS` - set true to use auth
- `YTSTORAGE_GRPC_TOKEN` - set token same as on service side

Check `services/storage/storage_proto/ytstorage.proto`. It must be same as one in `ytstorage` installation. Otherwise you need regenerate proto files.. Just run `gen_proto.sh` in the same dir.


### Video converting service (external)
This is separate service based on gRPC+protobuf and ffmpeg, allow to convert uploading video into different video/audio formats. It installs as separate service on the same or external server. See [its repo](https://github.com/sphynkx/ytconvert) for details about it's install and configuration.


### Caption generation service (external)
This is separate service based on gRPC+protobuf and faster-whisper. It installs as separate service on the same or external server. See [its repo](https://github.com/sphynkx/ytcms) for details about it's install and configuration.

Default config is 127.0.0.1:9099 but you may reconfigure it to multiserver configuration and redefine other params via `.env`:
```conf
YTCMS_SERVERS=192.168.7.20:9099,127.0.0.1:9099,[::1]:9099
YTCMS_TOKEN=CHANGE_ME
YTCMS_HEALTH_TIMEOUT=0.7
YTCMS_SERVER_TTL=10
YTCMS_AUDIO_PREPROCESS=demux
```
Also make sure that file `services/ytcms/ytcms_proto/captions.proto` is identical with one at `ytcms` service. If not - you have to regenerate stubs:
```bash
cd services/ytcms_proto
./gen_proto.sh
```


### Caption translation service (external)
This is separate service based on gRPC+protobuf and different translation providers. It installs as separate service on the same or external server. See [its repo](https://github.com/sphynkx/yttrans) for details about it's install and configuration.
At app config you need to set IP address (`YTTRANS_HOST`) and port (`YTTRANS_PORT`) of `yttrans` service, `YTTRANS_TOKEN` same as on service side.
Several servers can be listed in `YTTRANS_SERVERS` (the first healthy one is used), each with its own token after `@`. A service on a remote host (behind nginx with TLS) is written with the `grpcs://` scheme:
```conf
YTTRANS_SERVERS=192.168.7.3:9095@TOKEN1,grpcs://veda.example.org:8444@TOKEN2
#YTTRANS_TLS_CA_FILE=/path/to/ca.pem   # only for a certificate from a custom CA
```
Also make sure that file `services/yttrans/yttrans_proto/yttrans.proto` is identical with one at `yttrans` service. If not - you have to regenerate stubs:
```bash
cd services/yttrans_proto
./gen_proto.sh
```


### Video description and "Ask question" service (external, in development)
Separate service (`ytdesc`, [repo](https://github.com/sphynkx/ytdesc)): keeps a written description of a video and chats about it with a model. The app sends the content of the video's `description/` folder to the service once, creates a chat session per user and video, streams the answers and shows the timecodes from the answers as links to the video moment.
The feature is switched on by the server list (empty = disabled):
```conf
YTDESC_SERVERS=127.0.0.1:9097@TOKEN
#YTDESC_SERVERS=grpcs://veda.example.org:8445@TOKEN   # a remote service behind nginx with TLS
#YTDESC_TLS_CA_FILE=/path/to/ca.pem                   # only for a certificate from a custom CA
```
Every engine has its own token on the service side (`YTDESC_TOKENS=engine1=TOKEN1,engine2=TOKEN2`). Chats are stored on the service side only; deleting a video also deletes its chats.
Current state: a prototype page `/ask?v=VIDEO_ID` (link "Ask about video (prototype)" in the video management menu). The owner can build a simple prototype description from the captions; the real description generator comes later. Make sure that `services/ytdesc/ytdesc_proto/ytdesc.proto` is identical with one at `ytdesc` service. If not - regenerate stubs with `services/ytdesc/ytdesc_proto/gen_proto.sh` (use `grpcio-tools` of the same version as the runtime, `grpcio==1.66.1`).


#### Chat with Claude (Anthropic API) instead of the local model
The site itself calls Claude; the API key lives only in the site's `.env`, the `ytdesc` service never sees it. The service keeps the dialog (history, files, description cache) and gives the site the system prompt with the video knowledge (`BuildContext`); the site streams the answer from Claude and saves it back (`AppendTurn`). Key from https://console.anthropic.com (API keys), credits are bought at https://platform.claude.com/settings/billing (a Claude Pro subscription does not cover the API).
1. On the `ytdesc` server add `claude` to `YTDESC_MODELS` in its `.env` (`YTDESC_MODELS=qwen-fast,gemma-4b,claude`), restart `ytdesc`. The entry (`type: external`, `context_chars`) is in `config/models.json`.
2. On the site, in `.env`:
```conf
ANTHROPIC_API_KEY=sk-ant-...
#YTDESC_CLAUDE_MODEL=claude-sonnet-5-5   # claude-opus-5-5 is better and ~5x pricier, claude-haiku-5-5 is cheaper
#YTDESC_CLAUDE_MAX_TOKENS=2000
#YTDESC_CLAUDE_DAILY_LIMIT=60            # answers per user per day (cost guard), 0 = no limit
#YTDESC_CLAUDE_CACHE=1                   # the video knowledge is cached by Anthropic: repeat questions cost much less
#YTDESC_CLAUDE_FALLBACK=gemma-4b        # who answers when Claude cannot; empty = the first running local model of the service
#YTDESC_CLAUDE_BILLING_RETRY_MIN=10     # after "balance is empty" Claude is not tried for this long, then it is tried again
```
If Claude fails before the first word (empty balance, bad key, overload, no network), the SAME question is answered by the fallback local model, the chat shows a short italic notice, and Claude is paused for a few minutes (10 for an empty balance) and then tried again by itself: after you top up the balance nothing has to be restarted. While paused, the model name in the selector gets the note "paused, a local model answers". The pause lives in memory (a restart of `yurtube` clears it).
3. Restart `yurtube`. The chat model selector then offers "Claude (cloud, best quality) [model]". Without the key the entry is hidden. Errors (empty balance, bad key, rate limit) are shown in the chat in plain words. Usage numbers of every answer are written to the site log (`ytdesc.claude`).


#### Chat commands and special contexts (`/socio`)
Messages that start with `/` are commands of the chat; the service answers them itself, no model is called, and they are not part of the dialog the model sees. `/help` lists them, `/profiles` shows the available contexts, `/context` the active ones, `/off` switches everything off.
A context ("profile") is a prepared knowledge for a special field, a Markdown file in the `profiles/` folder **of the `ytdesc` service** (`YTDESC_PROFILES_DIR`); the site does not store it. `/socio` switches on the socionics context (`profiles/socionics.md`: Model A table, method, markup of the aspects), `/socio off` switches it off. The context lives in the chat session, goes into the system prompt before the video knowledge and works with any model, but the socionics one is meant for Claude (the confirmation says so). A profile may ask for longer answers (`max_tokens`), the site takes the bigger value. To add a field, put one more `.md` file with a header (`name`, `command`, `title`, `about`, `aliases`, `recommended_model`, `max_tokens`) into the folder, no restart is needed. Confirmations are in English; for Russian set `YTDESC_COMMANDS_LANG=ru` on the service.
Besides contexts there are **prompt commands**: files in `profiles/commands/` of the service. `/sociotype Name; traits; hypothesis: Zhukov, otherwise Napoleon` fills the template `profiles/commands/sociotype.md` (full Model A report with the author's requirements), switches the socionics context on and sends it to the model as an ordinary question; the chat shows the command as typed. The arguments are split by `;` into the fields named in the file header (`fields:`), missing ones are allowed except the first one (then the usage line is shown). `/help` lists the commands with their usage lines. Commands that only switch things (`/socio`, `/help`...) are answered by the service and cost nothing; a prompt command is a normal question to the model.
By default the chat declines requests that have nothing to do with the video (`YTDESC_OFFTOPIC=soft` on the service; `open` = answer anything), so the model on your API balance is not used as a general chatbot; questions that help to understand the video or its topic are still answered with general knowledge.
The aspect markup of the socionics context (`<span title="P, ЧЛ" class="socio-font">P</span>`) is drawn with the font `static/fonts/Socionic.woff` (`.ttf` is the same font); only this exact markup is turned into a font element, any other HTML from a model is shown as plain text.


### Comments service (external)
This is separate microservice for work with client side comments service. It communicates with CouchBase DB and exchanges info with app's client side part. To install and configure - see [ytcomments repo](https://github.com/sphynkx/ytcomments).

To configure app to work with service set options in the `.env`:
```conf
#YTCOMMENTS_ENABLED=false ## switch to legacy mech
YTCOMMENTS_ENABLED=true
YTCOMMENTS_TRANSPORT=grpc
YTCOMMENTS_ADDR=127.0.0.1:9093
YTCOMMENTS_TRANSPORT=grpc
YTCOMMENTS_TLS_ENABLED=false
YTCOMMENTS_TIMEOUT_MS=3000
YTCOMMENTS_FORCE_SERVICE_READ=1
```

Make sure that the `services/ytcomments/ytcomments.proto` is same as one for the `ytcomments`. Otherwise run `gen_proto.sh` to regenerate protobuf files.


### Sprites preview service (external)
This is separate service for generation sprites preview, based on gRPC+protobuf. It could be installed locally or on some other server. Download it from [this repository](https://github.com/sphynkx/ytsprites), follow [instructions](https://github.com/sphynkx/ytsprites/README.md) for install, configure and run. 

Default config is 127.0.0.1:9094 but you may reconfigure it to multiserver configuration and redefine other params via `.env`:
```conf
YTSPRITES_GRPC_ADDR="127.0.0.1:9094"
YTSPRITES_SERVERS=192.168.7.20:9094,127.0.0.1:9094,[::1]:9094
YTSPRITES_HEALTH_TIMEOUT=2.0
YTSPRITES_SERVER_TTL=10
YTSPRITES_TOKEN=CHANGE_ME
```
Also make sure that file `services/ytsprites/ytsprites_proto/ytsprites.proto` is identical with one at `ytsprites` service. If not - you have to regenerate stubs:
```bash
cd services/ytsprites/ytsprites_proto
./gen_proto.sh
```


### Admin panel (external)
Optional service for manage and monitor all YurTube app family. Recommend to install on some separate server and not configure for external access. Details see in [ytadmin repo](https://github.com/sphynkx/ytadmin).


## Run the app manually
Create system user for app, ensure storage directory exists and is writable:
```bash
sudo useradd --system --home-dir /var/www/yurtube --shell /usr/sbin/nologin yurtube || true
sudo chown -R yurtube:yurtube /var/www/yurtube
```
and:
```bash
./run.sh
```


## Configure as a systemd service (Fedora)
Copy systemd unit file:
```bash
cp install/yurtube.service /etc/systemd/system/yurtube.service
```
Make dir for logs:
```bash
mkdir -p /var/log/uvicorn
```
Reload and start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now yurtube.service
sudo systemctl status yurtube.service
journalctl -u yurtube.service -f
```
Firewall (if needed):
```bash
sudo firewall-cmd --add-port=8077/tcp --permanent
sudo firewall-cmd --reload
```


## Nginx
This is case of external hosting server that proxying to another server with app. On external hosting server - create `/etc/nginx/conf.d/yurtube.conf`:
```conf
# upstream to VM
upstream vm_app {
    server 192.168.7.3:8077;
    keepalive 32;
}

# May be duplicated with nginx.conf. First check `nginx -t`
proxy_buffering on;
proxy_buffers 64 16k;
proxy_busy_buffers_size 256k;
proxy_read_timeout 120s;
#sendfile on;
#tcp_nopush on;
#tcp_nodelay on;
#keepalive_timeout 65s;
open_file_cache max=1000 inactive=60s;
open_file_cache_valid 120s;
open_file_cache_min_uses 2;

# Dont forget create appropriate dirs:
# Previews cache
proxy_cache_path /var/cache/nginx/thumbs levels=1:2 keys_zone=thumbs:50m max_size=1g inactive=30d use_temp_path=off;

# Videos cache (slice, 206)
proxy_cache_path /var/cache/nginx/video levels=1:2 keys_zone=video:200m max_size=20g inactive=7d use_temp_path=off;

# Microchache for dynamicals
proxy_cache_path /var/cache/nginx/micro levels=1:2 keys_zone=micro:20m max_size=1g inactive=30s use_temp_path=off;

map $http_range $nocache_no_range {
    default 0;
    ""      1;
}


server {
    server_name  yurtube.sphynkx.org.ua;

    access_log   /var/log/nginx/yurtube-access.log  main;
    error_log    /var/log/nginx/yurtube-error.log;

    # Microcache for init state of player
    location /videos/react/state {
        # Cache key by `video_id`
        set $state_key "";
        if ($args ~* "video_id=([^&]+)") {
            set $state_key "state:$1";
        }

        proxy_cache micro;
        proxy_cache_key $state_key;
        proxy_cache_valid 200 5s;
        proxy_cache_lock on;
        add_header X-Microcache $upstream_cache_status always;

        proxy_http_version 1.1;
        proxy_set_header Host               $host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Proto  https;

        proxy_pass http://vm_app;
    }

    # Slice-cache for video (Range/206)
    # 1. Cache full 200
    # 2. Force snt to client 206 from cache
    # 3. Cache key w/o $slice_range !! Full 200
    location ~* ^/internal/storage/file/.+\.(webm|mp4|mkv|mov)$ {
        proxy_cache_key $uri;
        proxy_cache video;
        proxy_cache_methods GET HEAD;

        # Full cache
        proxy_cache_valid 200 7d;
        # Optional 206 caching for upstream
        proxy_cache_valid 206 7d;

        # Force send 206 to client from cached 200
        proxy_force_ranges on;

        proxy_cache_lock on;
        proxy_cache_background_update on;

        # Allow caching ignoring Set-Cookie
        proxy_ignore_headers Set-Cookie Expires;
        # Dont send them to client
        proxy_hide_header Set-Cookie;

        add_header X-Cache $upstream_cache_status always;
        add_header X-Video-Location "matched" always;

        proxy_http_version 1.1;
        proxy_set_header Host               $host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Proto  https;

        proxy_pass http://vm_app;
    }

    # Long cache for animated previews and other imgs
    location ~* ^/internal/storage/file/.+\.(jpg|jpeg|png|webp|gif)$ {
        proxy_cache thumbs;
        proxy_cache_valid 200 30d;
        proxy_cache_lock on;
        proxy_ignore_headers Expires Set-Cookie;
        add_header Cache-Control "public, max-age=2592000, immutable" always;
        add_header X-Cache $upstream_cache_status always;

        proxy_http_version 1.1;
        proxy_set_header Host               $host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Proto  https;

        proxy_pass http://vm_app;
    }

    location / {
        proxy_http_version 1.1;

        proxy_set_header Host               $host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Proto  https;

        proxy_pass http://vm_app;
    }
}
```

Then:
```bash
mkdir -p /var/cache/nginx/{micro,thumbs,video}
service nginx restart
letsencrypt
```
Choose subdomain and set option __2__. 

