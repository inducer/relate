Installation
============

RELATE requires Python 3.

Installation for Relate Development
-----------------------------------

Install `Node.js <https://nodejs.org>`__ and NPM.

Install `uv <https://docs.astral.sh/uv/>`__ to manage dependencies and virtual
environments::

    curl -LsSf https://astral.sh/uv/install.sh | sh

Note that this will put uv in your home directory and modify your
``$HOME/.profile``. If you don't like that, see the
`uv docs <https://docs.astral.sh/uv/getting-started/installation/>`__
for alternate installation options.

To install, clone the repository and enter it::

    git clone https://github.com/inducer/relate.git
    cd relate

Install the dependencies. Uv will automatically create a virtualenv
(in ``.venv```) for this::

    uv sync --all-extras --all-groups --no-group mypy --frozen

Copy (and, optionally, edit) the example configuration::

    cp local_settings_example.py local_settings.py
    $EDITOR local_settings.py

Email configuration
^^^^^^^^^^^^^^^^^^^

RELATE requires Django 6.1 or newer. Configure email delivery with ``MAILERS`` as shown in
``local_settings_example.py``. Backend constructor arguments belong in each
mailer's ``OPTIONS`` dictionary, using lowercase names such as ``host`` and
``username``.

RELATE uses the aliases ``robot``, ``no_reply``, ``notification``,
``grader_feedback``, ``student_interact``, and ``enroll`` for purpose-specific
email delivery. An omitted alias falls back to ``MAILERS["default"]``. Sender
address settings such as ``ROBOT_EMAIL_FROM`` and ``ENROLLMENT_EMAIL_FROM``
continue to control the sender independently of the mailer.

The legacy ``EMAIL_CONNECTIONS`` and ``EMAIL_CONNECTION_DEFAULT`` settings
are no longer supported. Move those connections into ``MAILERS``, renaming
``backend`` to ``BACKEND`` and placing the remaining options inside ``OPTIONS``.
To preserve a legacy default such as ``EMAIL_CONNECTION_DEFAULT = "robot"``,
also use that configuration for ``MAILERS["default"]``.

Continuing setup
^^^^^^^^^^^^^^^^

Initialize the database::

    uv run python manage.py migrate
    uv run python manage.py createsuperuser --username=$(whoami)

Retrieve frontend (JS/CSS) dependencies and build::

    npm install
    npm run build

Run the server::

    uv run python manage.py runserver

Open a browser to http://localhost:8000, sign in (your user name will be the
same as your system user name, or whatever ``whoami`` returned above) and select
"Set up new course".

As you play with the web interface, you may notice that some long-running tasks
just sit there: That is because RELATE relies on a task queue to process
those long-running tasks. Start a worker by running::

    celery worker -A relate

.. note::

    For Windows, you need first install `gevent` by::

        pip install gevent

    and then run::

        celery -A relate worker -P gevent

    See the `related issue <https://stackoverflow.com/a/47331438/3437454>`_ for more information.

To make this work, you also need a message broker running. This uses the
setting ``CELERY_BROKER_URL`` in ``local_settings.py`` and defaults to
``'amqp://'``.  With that setting, you need for example `RabbitMQ
<https://www.rabbitmq.com/>`_ or another implementation installed.  On
Debian-like Linux distributions (e.g. Ubuntu), the following should suffice::

    apt-get install rabbitmq-server

.. note::

    To install RabbitMQ for Windows, see `Installing on Windows
    <https://www.rabbitmq.com/install-windows.html>`_ for more information.

See the `Celery documentation
<http://docs.celeryproject.org/en/latest/userguide/configuration.html#std:setting-broker_url>`_
for more information on alternate brokers and settings.

Note that, due to limitations of the demo configuration (i.e. due to not having
out-of-process caches available), long-running tasks can only show
"PENDING/STARTED/SUCCESS/FAILURE" as their progress, but no more detailed
information. This will be better as soon as you provide actual caches (the "CACHES"
option :file:`local_settings.py`).


Code execution with rootless grading agents
-------------------------------------------

Code questions use standalone HTTPS grading agents, not a Docker daemon accessed
by Django. Deploy each agent as a dedicated unprivileged user with rootless
Podman and delegated cgroup v2 resource controllers, preferably on a separate
host or VM for untrusted submissions. The agent needs neither the RELATE
frontend nor its database. See the `grading agent deployment and protocol guide
<https://github.com/inducer/relate/blob/master/grading-run-agent/README.md>`_
for installation, service configuration, image allowlisting, and resource and
storage limits.

Configure the Django web and worker processes in :file:`local_settings.py`::

    RELATE_GRADING_AGENTS = ["https://grader.example.edu:9443"]
    RELATE_GRADING_CA_CERT = "/etc/relate/grading-server-ca.pem"
    RELATE_GRADING_CLIENT_CERT = "/etc/relate/grading-client.pem"
    RELATE_GRADING_CLIENT_KEY = "/etc/relate/grading-client.key"
    # Replace with your rebuilt image's actual immutable digest.
    RELATE_GRADING_IMAGE = "registry.example.edu/relate/graders/python@sha256:..."
    RELATE_GRADING_ALLOWED_IMAGES = [RELATE_GRADING_IMAGE]

``RELATE_GRADING_AGENTS`` is a nonempty list of HTTPS origins, without paths,
credentials, queries, or fragments. The CA bundle verifies agent server
certificates, including their hostnames; the client certificate and private key
identify RELATE to the agents. Mutual TLS is the default: configure each agent to
trust a dedicated client CA and restrict network access to trusted clients.
Protect private keys and never include them in runner images or requests.
``RELATE_GRADING_IMAGE`` selects the default runner image. Code pages may override
it with ``docker_image``; images must implement the stdio protocol below.
``RELATE_GRADING_ALLOWED_IMAGES`` is the centralized image allowlist in Django:
configure a list or tuple of nonempty, case-sensitive ``fnmatch`` patterns.
Both the default and page overrides must match at least one pattern; an empty
or unset allowlist denies all images, even cached images. The frontend checks
this policy before contacting agents, including discovery and image preparation
as part of grading. Invalid settings or denied images produce a grading
configuration error without sending a request.

Prefer exact immutable digest references as above. To trust an entire namespace,
use a pattern such as ``registry.example.edu/relate/graders/*``; ``*`` matches
across slashes, ``?`` matches one character, and ``[abc]`` matches a character
class. Patterns match the entire reference without normalization. Broad patterns
trust all matching images and tags; ``[\"*\"]`` allows every reference and is not
recommended. Digest pinning is recommended, not required: agents trust the
frontend's image selection and validate only reference syntax, with no separate
image allowlist or digest requirement. Protect access to agents accordingly.
Prepare images before enabling course content to avoid cold pulls on the
latency-sensitive submission path; direct administrative preparation requests
to agents are trusted operations, not checked by Django's allowlist.

For local testing without certificates, explicitly enable the loopback-only
exception on both sides. In the agent's JSON configuration, set
``"insecure_localhost": true`` and ``"host": "127.0.0.1"``; omit its three TLS
certificate/key fields. In :file:`local_settings.py`, use::

    RELATE_GRADING_INSECURE_LOCALHOST = True
    RELATE_GRADING_AGENTS = ["http://localhost:9443"]

Only the exact HTTP hosts ``localhost``, ``127.0.0.1``, and ``[::1]`` are accepted.
``localhost`` is pinned to ``127.0.0.1`` without DNS. Remote/wildcard binds and
other HTTP destinations are rejected. Client TLS settings may be omitted only
when all configured agents use local HTTP; HTTPS always requires certificates.
This exposes an unauthenticated agent to local users: never expose it through a
public proxy, tunnel, or port forward. The exception is disabled by default.

Scheduling uses short-lived process-local health/load hints and atomic admission
on each agent. Agent-local SQLite stores bounded execution results, deduplication
records, and image-cache metadata. No frontend database migrations or durable
job queue are required. Grading remains synchronous: a frontend process failure
can interrupt delivery of feedback; this is not durable asynchronous grading.

Agents also maintain one single-use pre-started container by default. Set the
agent's ``warm_image`` to an allowed digest-pinned reference to warm it at startup;
otherwise the reserve follows recently requested/prepared images, or a cached
image after restart. Warm and cold containers use the same no-arguments
``/opt/runcode/runcode`` protocol, including the mandatory readiness handshake
below (see also the agent guide). A matching request consumes the
reserve exactly once and immediately triggers replenishment; mismatched images
or a temporarily empty reserve use cold execution. Budget host resources for
``capacity + 1`` containers. The reserve is best-effort, not a guarantee against
cold starts during bursts or image/preparation failures. Set ``warm_enabled`` to
``false`` to disable it.

Optional client settings (all times in seconds) are:

* ``RELATE_GRADING_ADMISSION_TIMEOUT`` (15): total time to find capacity.
* ``RELATE_GRADING_HTTP_TIMEOUT`` (5): bound for each non-status HTTP request.
* ``RELATE_GRADING_STATUS_TIMEOUT`` (1) and
  ``RELATE_GRADING_STATUS_CACHE_SECONDS`` (2): status request bound and cache age.
* ``RELATE_GRADING_POLL_INTERVAL`` (0.25): delay between admission/result polls.
* ``RELATE_GRADING_PREPARATION_TIMEOUT`` (60): separate image preparation budget;
  it never enlarges the code question's execution timeout. Zero is cache-only.
  This must not exceed the agents' configured ``pull_timeout``.
* ``RELATE_GRADING_CLEANUP_TIMEOUT`` (30): additional result-wait budget for cleanup.
* ``RELATE_GRADING_MAX_RESULT_BYTES`` (16777216): maximum HTTP response size in bytes.

Migration from Docker-backed grading
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Replace the old ``RELATE_DOCKER_*`` settings with the settings above and remove
Django's Docker socket access/group membership. Configure and start agents before
switching the web and worker processes. Docker Swarm and the old HTTP runner
port are no longer used.

Rebuild custom runner images for the new single-shot stdio contract:
``/opt/runcode/runcode`` runs with no arguments and always emits and flushes the
exact ASCII bytes ``RELATE-RUNCODE-READY\n`` on stdout after imports, before
reading one JSON ``RunRequest`` from stdin through EOF. It then writes exactly
one JSON ``RunResponse`` to stdout and exits. No other protocol stdout is
permitted; keep diagnostics off protocol stdout.
Legacy images that start an HTTP server are incompatible; deploy new images and
update the agent allowlist and image references together. Consult the agent
guide above for the full container contract and mTLS deployment instructions.

Long-term maintenance
---------------------

As course content gets updated repeatedly, more and more little files get
created in the directories containing the course directories. Given enough
time, RELATE may eventually encounter this `issue in dulwich
<https://github.com/jelmer/dulwich/issues/281>`_, the software component that
RELATE uses to access git repositories. If it does, it will fail with
``IOError: [Errno 24] Too many open files``.

To prevent this from happening, it is advisable to occasionally run ``git repack -a -d``
on RELATE's git repositories. This may be accomplished by creating a
`Cron <https://en.wikipedia.org/wiki/Cron>`_ job running
a customized version of
`this script <https://github.com/inducer/relate/blob/master/repack-repositories.sh>`_.
This is needed about once every few hundred course update cycles, so relatively
infrequently.

Setting up SAML2
----------------

- Install ``xmlsec1``.

- Flip ``RELATE_SIGN_IN_BY_SAML2_ENABLED`` to ``True``.

- Edit :file:`saml_config.py` using :file:`saml_config.py.example`
  as a guide.

Setting up Social Authentication (Google as an example)
-------------------------------------------------------

- Go to the `Google Developer Console <https://console.developers.google.com>`__.
- Create a project.
- Create an OAuth consent screen. You'll only need the ``.../auth/userinfo.email``
  and ``.../auth/userinfo.profile`` scopes.
- Under "Credentials", create an OAuth 2.0 Client ID. Enter your equivalent of
  ``https://relate.cs.illinois.edu/social-auth/complete/google-oauth2/`` as
  an authorized redirect URI. For testing, you can also add
  ``http://localhost:8000/social-auth/complete/google-oauth2/``.
  You do not need any authorized JavaScript origins.
- Add ``"social_core.backends.google.GoogleOAuth2"`` to
  ``RELATE_SOCIAL_AUTH_BACKENDS``.
- Copy the Client ID into ``SOCIAL_AUTH_GOOGLE_OAUTH2_KEY``, and the
  Client Secret from the developer console into ``SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET``.
- Restart your server. You should be good to go.

Deployment
----------

The following assumes you are using systemd on your deployment system.

Additional Setup Steps for Deploying to Production
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

*   Install nginx for reverse proxying. See below for configuration.
*   Install a systemd service file to start/manage the app server.
*   Use postgres as a database. You need to create a user and a database that relate
    will use and enter the details (database name, user name, password) into
    :file:`local_settings.py`. You will also need to::

        uv sync --extra postgres

*   The directory specified under ``GIT_ROOT`` must be owned by the user
    running Relate.

*   Run::

        ./collectstatic.sh

    to assemble the required collection of static files to be served, as the
    production app server will not serve them (unlike the dev server).

    (Do not run ``python manage.py collectstatic`` directly; it will fail
    because it cannot resolve some source map URLs in mathjax.)

Starting the app server
^^^^^^^^^^^^^^^^^^^^^^^

The following should be in :file:`"/etc/systemd/system/relate.service"`.
The file contains example values for a deployment on a VM with 16 GiB of RAM,
adapt as needed::

    [Unit]
    Description=RELATE via Granian
    After=network.target

    [Service]
    #Type=forking
    User=www-data
    Group=www-data

    WorkingDirectory=/home/andreas/relate

    KillMode=control-group
    SendSIGKILL=yes
    TimeoutStopSec=30s

    # Example aggregate limits for the entire service cgroup, including the
    # Granian master, workers, timeout helper processes, and transient workers
    # during respawn. Size these based on observed MemoryCurrent/MemoryPeak and
    # the memory available on the host. These are not equivalent to
    # GRANIAN_WORKERS_MAX_RSS multiplied by GRANIAN_WORKERS.
    MemoryHigh=8000M
    MemoryMax=9000M
    OOMPolicy=kill
    Restart=on-failure
    RestartSec=5s

    # Includes every process and thread in the unit. With four WSGI blocking
    # threads per Granian worker, this leaves headroom for Granian runtime
    # threads, timeout helpers, and worker replacement. Verify this limit under
    # load using the service's TasksCurrent value.
    TasksMax=512

    Environment="GRANIAN_HOST=127.0.0.1"
    Environment="GRANIAN_PORT=8123"
    Environment="GRANIAN_WORKERS=12"
    Environment="GRANIAN_BLOCKING_THREADS=4"
    Environment="GRANIAN_WORKERS_MAX_RSS=500"
    Environment="GRANIAN_WORKERS_KILL_TIMEOUT=30"
    Environment="GRANIAN_INTERFACE=wsgi"
    Environment="GRANIAN_RESPAWN_FAILED_WORKERS=true"

    ExecStart=/home/andreas/relate/.venv/bin/granian relate.wsgi:application

    [Install]
    WantedBy=multi-user.target

Make sure to change the paths (in ``WorkingDirectory`` and ``ExecStart``) appropriately.

Then run::

    # systemctl daemon-reload
    # systemctl enable relate
    # systemctl start relate

Configuring nginx
^^^^^^^^^^^^^^^^^

Adapt the following snippet to serve as part of your `nginx
<http://nginx.org>`_ configuration::

    server {
      listen *:80;
      listen [::]:80;
      server_name relate.cs.illinois.edu;

      rewrite ^ https://$server_name$request_uri? permanent;  # enforce https

      add_header X-Frame-Options SAMEORIGIN;
    }

    server {
      listen *:443 ssl;
      listen [::]:443 ssl;

      ssl_certificate /etc/certs/2015-01/relate-combined.crt;
      ssl_certificate_key /etc/certs/2015-01/relate.key;

      client_max_body_size 100M;

      location / {
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;

        proxy_read_timeout 300;
        proxy_connect_timeout 30;

        proxy_pass http://127.0.0.1:8123;
      }

      location /static {
        alias /home/andreas/relate/static;
      }
      location /media {
        alias /home/andreas/relate/media;
      }

      add_header X-Frame-Options SAMEORIGIN;
    }


Starting the message queue workers
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use a variant of this as :file:`/etc/systemd/system/relate-celery.service`::

    [Unit]
    Description=Celery workers for RELATE
    After=network.target

    [Service]
    Type=forking
    User=www-data
    Group=www-data

    WorkingDirectory=/home/andreas/relate

    PermissionsStartOnly=true
    ExecStartPre=/bin/mkdir -p /var/run/celery
    ExecStartPre=/bin/chown -R www-data:www-data /var/run/celery/

    ExecStart=/home/andreas/my-relate-env/bin/celery -A relate multi start worker \
        --pidfile=/var/run/celery/celery.pid \
        --logfile=/var/log/celery/celery.log --loglevel="INFO"
    ExecStop=/home/andreas/my-relate-env/bin/celery multi stopwait worker \
        --pidfile=/var/run/celery/celery.pid

    [Install]
    WantedBy=multi-user.target

Create the directories :file:`/var/run/celery` and :file:`/var/log/celery` and
give ownership to ``www-data``::

    # mkdir /var/{run,log}/celery
    # chown www-data.www-data /var/{run,log}/celery

Then run::

    # systemctl daemon-reload
    # systemctl start relate-celery.service
    # systemctl status relate-celery.service
    # systemctl enable relate-celery.service

Minimal Install for Validating Course Content
---------------------------------------------

Enabling I18n support/Translating RELATE into other Languages
=============================================================

Creating New Translations
-------------------------

RELATE is translatable into languages other than English. Run the
following command::

    django-admin makemessages -l de

This will generate a message file for German, where the locale name ``de``
stands for Germany. The message file located in the ``locale`` directory
of your RELATE installation. For example, the above command will generate
a message file ``django.po`` in ``/project/root/locale/de/LC_MESSAGES``.

Edit ``django.po``. For each ``msgid`` string, put it's translation in
``msgstr`` right below. ``msgctxt`` strings, along with the commented
``Translators:`` strings above some ``msgid`` strings, are used to provide
more information for better understanding of the text to be translated.
A Simplified Chinese version (demo) of translation is included for Chinese
users, with locale name ``zh_HANS``.

Enabling Translations
---------------------

When translations are done, run the following command in root directory::

    django-admin compilemessages -l de

Your translations are ready for use. If you translate RELATE, please submit
your translations for inclusion into the RELATE itself.

To enable the translations, open your ``local_settings.py``, uncomment the
``LANGUAGE_CODE`` string and change 'en-us' to the locale name of your
language.

For more instructions, please refer to `Localization: how to create
language files <https://docs.djangoproject.com/en/dev/topics/i18n/translation/#localization-how-to-create-language-files>`_.

.. _cli:

Installing the Command Line Interface
-------------------------------------

Install `uv <https://docs.astral.sh/uv/>`__ to manage dependencies and virtual
environments::

    curl -LsSf https://astral.sh/uv/install.sh | sh

Then, download relate::

    git clone https://github.com/inducer/relate.git
    cd relate

Next, install Relate and its dependencies::

    uv sync --frozen --no-dev

In order to use the ``relate`` command, you need to activate the virtualenv that
was created::

    source ~/path/to/relate/checkout/.venv/bin/activate

A number of additional functionalities (such as ``relate test-code``) are
also available from the ``relate`` command.

User-visible Changes
====================

Version 2022.1
--------------

* In March 2022 (specifically, with
  `this pull request <https://github.com/inducer/relate/pull/892>`__),
  Relate adopted Bootstrap 5, which brought with it some changes that might
  affect courses that relied on CSS or other markup features specific to
  Bootstrap 3. For comprehensive advice on how to port your content to
  the upgraded CSS framework, see the `official porting guide
  <https://getbootstrap.com/docs/4.6/migration/>`__.  Here are some specific
  tips on migrating your course content that may suffice for simple cases:

  * The CSS class ``btn-default`` was removed. Use ``btn-secondary`` instead.
    Potentially consider the new ``btn-outline-{primary,secondary}``.

  * If you have collapsing panels in your course content, you may use markup
    like the following instead:

    .. code:: html

        <div class="card mb-3" markdown="block">
          <div class="card-header">
            <h5 class="card-title dropdown-toggle">
              <a class="text-decoration-none link-secondary"
                data-bs-toggle="collapse" href="#starter-code" aria-expanded="false" aria-controls="starter-code">
                  Header
              </a>
            </h5>
          </div>
          <div id="starter-code" class="collapse">
           <div class="card-body">
             Content
           </div>
          </div>
        </div>

    If you are looking for an updated version of the ``collapsible`` macro from
    the sample content, you may find it `here
    <https://github.com/inducer/relate-sample/blob/0a7019584fda7ea0b91cc3fd370b799df249460a/content-macros.jinja#L18-L34>`__.

  * Relate has also dropped "Font Awesome" (which is no longer maintained in
    open-source form) in favor of `Bootstrap Icons
    <https://icons.getbootstrap.com/>`__, which provides a similar icons with a
    look consistent with Bootstrap. In many cases, all that is required is
    to switch ``fa fa-key`` CSS classes to ``bi bi-key`` (or similar).
    See the full list of available icons `here <https://icons.getbootstrap.com/>`__.

* Relate can now automatically compute point counts/percentages from
  human-provided feedback. See :ref:`points-from-feedback`.

Version 2015.1
--------------

First public release.

License
=======

.. include:: ../LICENSE
