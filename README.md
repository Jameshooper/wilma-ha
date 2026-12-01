# Wilma Home Assistant Integration

A custom Home Assistant integration that monitors the [Wilma](https://www.visma.com/finland/wilma/) school portal and exposes upcoming exams and school messages as sensors.

## Features

### Exams
- One sensor per child showing upcoming exam count
- Exam details available as sensor attributes (date, topic, subject, teacher)
- Fires `wilma_new_exam` event when a new exam appears — use for Telegram notifications

### Messages
- One sensor per child showing unread message count
- Fetches the 10 latest messages per child each poll cycle
- Message body, sender, subject and timestamp available as sensor attributes
- Fires `wilma_new_message` event when a new message arrives — use for Telegram notifications
- Built-in sender filter ("spam filter"): configure glob patterns (e.g. `*smith*`) to only track messages from specific teachers — leave blank to track all

### Homework
- Homework sensor per child: the state is the latest item, the full list is in the attributes
- Fires `wilma_new_homework` when a new entry appears

### Timetable
- A calendar entity per child with every lesson (subject, room, teacher)
- A schedule sensor showing the current or next lesson, today's lessons and the next school day. The next school day is the next date that really has lessons, so Friday points at Monday and a midweek holiday is skipped (`next_school_day_skips_a_weekday`)

### Grades, attendance notes and news
- Grades sensor: latest grade, recent grades in the attributes
- Attendance sensor: lesson notes (*merkinnät*) such as absences, from the last 30 days
- News sensor: the latest school bulletins

### Actionable summary
- A rule-based sensor counting what needs attention: exams within 3 days, absence notes, weekly letters. It does not read message text for buried details — pass the message bodies to a conversation agent if you want that

### Reliability
- If Wilma shows the login page instead of data (an expired session), the integration logs in again and retries once
- Wilma allows one active login per account. If it is in use elsewhere (browser, phone app), the integration waits and retries once. If that still fails, **the sensors keep their last data** and show the reason in the `wilma_login_error` attribute. Consider a separate Wilma login for Home Assistant if your school allows several guardians
- If only one of grades, attendance, news or the overview fails, the others still update
- Accounts with two-factor authentication are supported (see below)

### General
- Children are auto-discovered after login — no manual ID lookup needed
- Choose which children get entities, during setup or later under Configure
- Configurable poll interval, message limit, and sender filters — all via the UI
- English and Finnish translations

## Screenshots

| Setup | Options |
|---|---|
| ![Config flow](docs/screenshots/config_flow.png) | ![Options](docs/screenshots/options_flow.png) |

| Sensors | Telegram notification |
|---|---|
| ![Sensors](docs/screenshots/sensors.png) | ![Telegram](docs/screenshots/telegram.png) |

## Installation via HACS

1. Add this repository as a custom repository in HACS (category: Integration)
2. Install **Wilma** from HACS
3. Restart Home Assistant
4. Go to **Settings → Devices & Services → Add Integration** and search for **Wilma**
5. Enter your Wilma URL, username and password — children are discovered automatically

## Configuration

All configuration is done through the UI. No changes to `configuration.yaml` are needed.

| Field | Example | Description |
|---|---|---|
| Wilma URL | `https://yourschool.inschool.fi` | Base URL of your school's Wilma instance |
| Username | `your@email.com` | Your Wilma login email |
| Password | | Your Wilma password |
| TOTP secret | | Only if the account has two-factor authentication: the base32 key or `otpauth://` link from your authenticator setup. A one-time code is not enough, because the integration logs in on every update |

The following options can be changed after setup via the **Configure** button on the integration page:

| Option | Default | Description |
|---|---|---|
| Poll interval | `14400` | Seconds between Wilma polls |
| Sender filters | *(blank)* | Comma-separated glob patterns, e.g. `*smith*, *jones*` — blank means all senders |
| Message limit | `10` | Max messages fetched per child per poll |
| Students | all | Which children get entities |

### Credential storage

Credentials are stored in Home Assistant's config entry storage (`/.storage/core.config_entries`) and are never exposed through the HA UI or API. This is the standard HA mechanism used by all integrations that require authentication — the same way integrations like Spotify or Google handle credentials. Note that the storage file itself is not encrypted at rest; secure your Home Assistant instance accordingly.

## Sensor attributes

### Exam sensor (`sensor.wilma_<child_name>`)

| Attribute | Description |
|---|---|
| `exams` | List of all upcoming exams |
| `next_exam` | The next upcoming exam |
| `next_exam_date` | ISO date of the next exam (e.g. `2026-04-20`) |

Each exam in the list has: `date`, `date_iso`, `topic`, `subject`, `group`, `teacher`, `details`.

![Message sensor attributes](docs/screenshots/message_attributes.png)

### Message sensor (`sensor.wilma_<child_name>_messages`)

State = number of unread messages in the current window.

| Attribute | Description |
|---|---|
| `messages` | List of fetched messages (up to the configured limit) |
| `latest_message` | The most recent message |

Each message in the list has: `id`, `subject`, `sender`, `sender_id`, `sent`, `is_unread`, `body`, `url`.

### Other sensors

All sensors keep the short summary in the state and the full lists in the attributes. Use a Markdown card to display them. Each sensor also has `wilma_login_error` while the last refresh failed.

| Sensor | State | Key attributes |
|---|---|---|
| `sensor.wilma_<child>_homework` | latest item | `count`, `items`, `latest_homework`, `subjects` |
| `sensor.wilma_<child>_grades` | latest grade | `count`, `recent_grades`, `latest_grade` |
| `sensor.wilma_<child>_attendance` | latest lesson note | `count`, `lesson_notes`, `latest_note` |
| `sensor.wilma_<child>_news` | latest bulletin title | `count`, `recent_news`, `latest_news` |
| `sensor.wilma_<child>_schedule` | current or next lesson | `lessons_today`, `next_school_day`, `lessons_next_school_day`, `next_school_day_skips_a_weekday` |
| `sensor.wilma_<child>_summary` | items needing attention | `items`, `counts` |
| `calendar.wilma_<child>_timetable` | lesson in progress | — |

Each poll makes about five requests per child (exams, messages, overview, attendance, news) plus one per message body. The default interval is 4 hours.

## Automations

See [`docs/automations_example.yaml`](docs/automations_example.yaml) for example automations:
- Telegram notification on new exam
- Daily reminder 1 and 3 days before an exam
- `/exams` Telegram command to list all upcoming exams
- Telegram notification on new message
- Telegram notification on new homework, and an evening reminder for tomorrow's homework

## Acknowledgments

The homework, timetable and calendar features were inspired by [zpmod/wilma-school-ai](https://github.com/zpmod/wilma-school-ai) (MIT). The grades, attendance notes, news, schedule sensor, session re-login, overlapping-login handling, keep-last-data behaviour, TOTP login, student selection, Finnish translation and rule-based summary were inspired by [Arvekari/Wilma-HA](https://github.com/Arvekari/Wilma-HA) (MIT), which is itself a Python port of [aikarjal/wilmai](https://github.com/aikarjal/wilmai) (MIT). The code here was written for this integration's structure and does not copy theirs; the Wilma endpoints and page structures it reads are the same ones those projects document.

## Disclaimer

This is an unofficial, personal open-source project and is not affiliated with, endorsed by, or connected to Visma or the Wilma school portal in any way. Use at your own risk. The author takes no responsibility for any issues arising from the use of this integration, including but not limited to data loss, incorrect data, or service disruptions. Users are responsible for ensuring their use complies with their school's Wilma terms of service.

## Tools

`tools/wilma_client.py` is a standalone test script for verifying connectivity and inspecting raw data without Home Assistant:

```bash
python tools/wilma_client.py
```
