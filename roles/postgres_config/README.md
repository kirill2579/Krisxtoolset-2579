# postgres_config

Простой отдельный этап настройки **уже существующего пакетного кластера**
Debian/Ubuntu или FreeBSD 15+ (профиль и ограничения FreeBSD ниже). На Linux установка остаётся в `krisx.ops.pkg_repo` / `krisx.ops.pkg_install`. Эта роль не создаёт
кластер, не запускает остановленный сервер, не настраивает реплики/HBA/SQL-доступы
и не переключает этапы автоматически. Старый standalone-кластер `18/krisx` и его
playbook не мигрируются и не заменяются этой ролью.

## Переменные

Все проектные значения задайте в соответствующих `group_vars`, например:

```yaml
postgres_version: '18'
postgres_cluster: main
postgres_config_allow_restart: false
postgres_config:
  listen_addresses: localhost
  shared_buffers: 128MB
  work_mem: 16MB
  max_connections: 100
  log_min_duration_statement: 1000
  password_encryption: scram-sha-256
```

Существующая карта `postgres_config` сохраняется: boolean, конечные числа и
однострочные строки. Версия и имя кластера выбираются явно. `main` — стандартное
имя, не результат автоматического поиска. Имя допускает буквы, цифры и `_`.
На Debian/Ubuntu роль требует `become: true`, установленный server/client/common и systemd.

Для TLS задайте `postgres_config.ssl: true` и явные controller paths cert/key/issuer CA
по контракту ниже. Роль подставляет native cert/key paths после проверки комплекта.
`ssl_ca_file` нужен для проверки клиентских сертификатов и задаётся отдельно только
при соответствующей политике доступа. Успешный reload не заменяет TLS-handshake
тест с нужным именем сервера и CA.

## Поведение

1. Проверяет выбранные `/etc/postgresql/<version>/<cluster>/postgresql.conf`,
   существующий data directory и major version. Для работающего сервера читает
   реальный socket/port из его `postmaster.pid` и проверяет SQL-идентичность
   `config_file`, `data_directory`, версии. Не использует umbrella unit
   `postgresql.service` и не присваивает себе чужой процесс.
2. Сохраняет все посторонние настройки/комментарии. В конце основного файла
   обновляет только блок `KRISXTOOLSET POSTGRES_CONFIG`. Удаление ключа из карты
   убирает его из этого блока; более ранняя системная настройка или default снова
   могут действовать. Пустая карта удаляет только ранее созданный блок.
3. Создаёт временный кандидат **в той же директории**, чтобы относительные
   `include` / `include_dir` сохранили смысл. PostgreSQL проверяет синтаксис и типы
   через `postgres -C` от пользователя postgres **до** атомарной замены.
   Владелец, группа и режим существующего файла сохраняются.
4. Работающему кластеру посылает только `pg_reload_conf()` и проверяет смену
   `pg_conf_load_time`, отсутствие ошибок и неизменность времени старта. Повторный
   запуск с тем же файлом тоже выполняет reload: это завершает возможный ранее
   прерванный reload, но не переписывает файл и не рестартует сервер.
5. Показывает `pending_restart`. Без явного `postgres_config_allow_restart: true`
   рестарта нет. Настройки вроде `shared_buffers`, `max_connections` и
   `listen_addresses` могут остаться ожидающими рестарта после успешного reload.
6. При разрешённом рестарте применяет **все** ожидающие настройки выбранного
   кластера, включая ранее отложенные или внешние. Это работает и на повторном
   запуске без изменений файла, в том числе после удаления параметра из карты.
   После согласованного окна верните флаг в `false`.

Остановленный кластер получает проверенный конфиг и остаётся остановленным,
даже если разрешён рестарт. Первый start выполняется отдельным явным действием
оператора; `pending_restart` для остановленного сервера не измеряется (`null`).
Роль не делает `initdb`, `pg_createcluster`, `pg_dropcluster`, `pg_basebackup`,
не удаляет данные и не меняет `start.conf` или systemd unit.

Изменение data/config/HBA/ident paths, порта, socket paths и параметров подключения
реплики не входит в этот первый контракт. Эти ключи отвергаются до записи.
Нужный endpoint уже работающего кластера берётся из PID-файла, а не из нового
конфига. HBA и репликация остаются отдельными явными этапами.

`ALTER SYSTEM`, перекрывающий переданные ключи, вызывает отказ без исправления
чужих overrides. Перекрывающие параметры командной строки сервера также
отвергаются. Проверяется последний источник параметра в
`pg_file_settings`; просто записанный, но перекрытый параметр не считается успехом.
Изменять конфиг параллельно этой роли не следует: обнаруженное конкурентное
изменение не перезаписывается.

## Отказ и границы проверки

Если применение не удалось, роль восстанавливает исходные bytes/metadata, когда
файл по-прежнему содержит её кандидат. После попытки reload восстановление
использует только reload. После явно разрешённой попытки restart допустима одна
попытка recovery restart; если systemd ещё занят и исход операции неясен,
второй restart не посылается. Любое восстановление оставляет запуск с ошибкой и
сообщением для проверки оператором, а не выдаёт ложный успех.

`postgres -C` проверяет parsing/types, но не гарантирует успешный запуск с
доступными RAM, preload-библиотеками, TLS/HBA-файлами и всеми внешними ресурсами.
Параметры уровня role/database/session могут отдельно влиять на подключения.
Роль не обещает доступность приложения или отсутствие краткого разрыва при
согласованном restart. Check mode намеренно отклоняется; `--syntax-check` доступен.

## Подключение

Используйте [пример playbook](../../examples/postgres_config.yml) или добавьте явный этап в свой playbook:

```yaml
- name: Apply PostgreSQL configuration
  hosts: postgres_hosts
  become: true
  gather_facts: true
  serial: 1
  any_errors_fatal: true
  roles:
    - {role: krisx.ops.postgres_config, tags: [postgres_config]}
```

Значения остаются в `group_vars/postgres_hosts/postgres_config.yml`. Для другого
проекта выбирается его inventory group и его group_vars; роль сама проект не
ищет. Существующие playbooks для `18/krisx` не переключайте на `main` автоматически.

## Проверки

```sh
python -m pytest -q tests/test_postgres_config_role.py tests/test_postgres_config_ansible.py
POSTGRES_TEST_BINDIR=/usr/lib/postgresql/18/bin python -m pytest -q tests/test_postgres_config_native.py
```

Первый набор — offline-контракт файлов/операций с явно моделируемыми PostgreSQL
и systemd. Второй создаёт только новый временный Unix-socket-only PostgreSQL,
проверяет настоящий parser/reload/pending_restart и не принимает inventory/DSN.
Он пропускается, если native binaries недоступны. Это не production deployment.

Источники: [pg_settings](https://www.postgresql.org/docs/18/view-pg-settings.html),
[pg_file_settings](https://www.postgresql.org/docs/18/view-pg-file-settings.html),
[postgres -C](https://www.postgresql.org/docs/18/app-postgres.html).


## Сертификаты с контроллера и системное доверие

CA и leaf-сертификаты создаются только на контроллере, вне этой роли. Сервисная роль принимает
явные controller source paths и не выпускает сертификаты.
`postgres_config_manage_tls: true` включает доставку cert/key выбранным хостам;
по умолчанию доставка выключена. CA private key никогда не передаётся на сервер.

```yaml
postgres_config_manage_tls: true
postgres_config_tls_cert_src: /secure/pki/CHANGEME/fullchain.pem
postgres_config_tls_key_src: /secure/pki/CHANGEME/key.pem
postgres_config_tls_issuer_ca_src: /secure/pki/ca/ca.pem
```

Все три пути обязательны, абсолютны и относятся к контроллеру. Private key должен
быть обычным файлом (не symlink) с mode `0400`/`0600`; Ansible Vault допускается.
Ключ должен быть без парольной фразы. Leaf/fullchain и key проверяются вместе,
CA проверяется как PEM, цепочка/срок действия/serverAuth проверяются OpenSSL.
Это не проверяет SAN против конкретного имени/IP клиента: проверяйте identity
через реальное клиентское подключение с verify-full. Python ssl и OpenSSL 3 должны
быть доступны на target; -no-CApath/-no-CAstore исключают ambient trust.

Роль доставляет комплект в `postgres_config_tls_directory/<sha256>/` (каталог `0700`,
файлы `0600`, владелец service user). Хеш вычисляется по всему комплекту;
ключ не попадает в лог или diff. Активная конфигурация переключается только после
успешной проверки полного комплекта. Не задавайте одновременно native cert/key
file overrides, которыми владеет этот режим. Старые каталоги сохраняются для
rollback, автоматически не удаляются. Не изменяйте их вручную; сериализуйте запуски.
Роль не сравнивает выбранный ключ с ключом активного комплекта. Если явно выбрать
другой ключ и подходящий сертификат, configure установит новый комплект и
переключит конфигурацию на него. Это ротация ключа, которую нужно заранее
запланировать. Для миграции без ротации сначала перенесите существующий ключ
в каталог выпуска на контроллере и убедитесь, что выбран именно он.
Если проверка/активация не удалась, может остаться неактивный каталог с закрытыми
правами; это не означает успешную ротацию.

`postgres_config_tls_issuer_ca_src` нужен только для проверки issuer server leaf.
Он доставляется как `issuer-ca.pem` и не становится CA доверия для клиентов или backend.
Доверенные CA устанавливаются отдельно в системное хранилище.
При необходимости проверки peer-сертификатов явно задайте `postgres_config.ssl_ca_file`
на `/etc/ssl/certs/ca-certificates.crt`. Наличие issuer CA не включает mTLS,
не изменяет HBA или TLS-политику. Issuer CA и доверенные peer CA могут отличаться.
Base directory должен быть отдельным пустым каталогом либо каталогом с marker этой
роли; роль отказывается менять владельца непустых чужих каталогов.

Явно задайте `postgres_config.ssl: true`. Роль подставляет `ssl_cert_file`,
`ssl_key_file`. Остальные настройки, включая HBA, остаются у оператора.
Работающий кластер получает существующий проверяемый reload; остановленный остаётся
остановленным. После ротации проверяйте новые TLS подключения, не только прежнюю сессию.

Успешный reload не является доказательством активного TLS context PostgreSQL:
при ошибке его загрузки сервер может сохранить прежний context. Preflight Python ssl
не воспроизводит все ssl_* настройки PostgreSQL. После применения обязательно проверьте
свежий TLS handshake с клиентского узла, fingerprint нового leaf и verify-full,
а также журнал PostgreSQL. Роль не заявляет автоматическое подтверждение fingerprint.


## FreeBSD 15+: только управление существующим экземпляром

FreeBSD backend не устанавливает пакеты/Python/OpenSSL, не выполняет `initdb`,
не создаёт кластер или rc script и не меняет `rc.conf`/автозапуск. Нужны заранее
установленные PostgreSQL server/client, Python 3.9+ и существующая учётка сервиса.
Для TLS нужны Python ssl и OpenSSL 3. CA/сертификаты выпускаются только на контроллере.
`become: true` повышает до root; на FreeBSD модуль сам сбрасывает UID/GID для native
PostgreSQL команд, без Linux `runuser` и без необходимости пароля аккаунта PostgreSQL.

```yaml
postgres_version: '18'
postgres_cluster: main                 # Логическое имя для отчёта; не Debian discovery.
postgres_os_user: postgres
postgres_os_group: postgres
postgres_admin_login_user: postgres    # Совпадает с OS user; локальная peer-аутентификация.
postgres_config_dir: /var/db/postgres/data18
postgres_config_file: /var/db/postgres/data18/postgresql.conf
postgres_data_dir: /var/db/postgres/data18
postgres_bin_dir: /usr/local/bin
postgres_socket_dir: /tmp
postgres_port: 5432
postgres_service_name: postgresql
postgres_service_profile: ''           # Или один заранее настроенный rc profile.
postgres_config_allow_restart: false
postgres_config:
  work_mem: 16MB
```

Пути, порт и бинарники относятся к уже существующему экземпляру. Роль сверяет их
с native config, `PG_VERSION`, running PID/socket и SQL identity. Имена SQL/OS admin
должны совпадать; запросы идут по Unix socket без пароля, DB admin должен быть
superuser. TLS user/group на Linux по умолчанию остались `postgres:postgres`.
Параметры не перемещают config/data и не создают новый экземпляр. Для нескольких
экземпляров вызывайте роль отдельно с полным набором их параметров; `service_profile`
выбирает существующий профиль rc. Запуск общего service status по нескольким
работающим профилям отвергается как неоднозначный.

На FreeBSD сравниваются `pg_ctl -D DATA status` и `service NAME onestatus [PROFILE]`.
Работающие процессы обязаны иметь один и тот же PID, совпадающий с `postmaster.pid`.
Остановленный сервер сохраняет новый валидный конфиг **без запуска**. Для работающего
сервера reload выполняется SQL-сигналом с проверкой identity, а не через rc start.
На FreeBSD автоматический restart **не поддерживается**: `postgres_config_allow_restart: true`
отклоняется до доставки TLS и изменения конфига, даже для остановленной службы.
PID доказывает текущий экземпляр, но не параметры следующего запуска из rc (binary/flags).
Поэтому настройки, требующие restart, остаются `pending_restart` до ручного перезапуска
после проверки оператором rc-конфигурации. Linux opt-in restart/recovery-политика не изменена.

Поддерживается штатный rc script порта PostgreSQL (включая явно выбранный profile)
с выводом `pg_ctl status` на английском (`LC_ALL=C`). Произвольные сторонние rc scripts,
service jails, нестандартные login-class ограничения, смена пользователя/rc-конфигурации
во время запуска не покрыты этой приёмкой. Роль не переписывает rc и не адаптирует
неподдерживаемую службу молча. Не запускайте её одновременно с ручным lifecycle/upgrade.

### Приёмка FreeBSD

Локальные тесты моделируют rc/PostgreSQL и **не подтверждают native FreeBSD**.
На выделенном тестовом хосте проверить:
1. установленную версию, явные пути, peer login и отдельный instance/profile;
2. reload работающего экземпляра без изменения start time;
3. второй запуск без изменения файла, Linux regression отдельно;
4. остановленный экземпляр: валидный конфиг записан, процесс не запущен, rc.conf неизменён;
5. неверные пути/PID/major version и синтаксис: отказ до замены;
6. отказ при opt-in restart до изменений; pending_restart при reload-only;
7. при TLS новый verify-full handshake и журнал, не только старую сессию.

Offline: `python -m pytest -q tests/test_postgres_config_freebsd.py tests/test_postgres_config_role.py tests/test_postgres_config_ansible.py`.
