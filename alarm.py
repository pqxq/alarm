import os
import sys
import time
import ctypes
import logging
from logging.handlers import RotatingFileHandler
import requests
from winotify import Notification, audio
from dotenv import load_dotenv


def get_base_dir():
    """Повертає директорію поруч із .exe (або .py при запуску з сирців)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = get_base_dir()
LOG_PATH = os.path.join(BASE_DIR, "alarm.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        RotatingFileHandler(LOG_PATH, maxBytes=512 * 1024, backupCount=1, encoding="utf-8")
    ]
)


def ensure_single_instance():
    """Запобігає запуску другої копії програми у фоні."""
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\MykolaivAlarmMonitor_Mutex")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        sys.exit(0)
    return handle


def show_error_box(text):
    """Показує системне вікно помилки (корисно при збірці з --noconsole)."""
    ctypes.windll.user32.MessageBoxW(0, text, "Повітряна Тривога — Помилка", 0x10)


load_dotenv(os.path.join(BASE_DIR, ".env"))

API_KEY = os.environ.get("API", "").strip()
if not API_KEY:
    msg = f"Змінну API не знайдено!\nПеревірте наявність файлу .env у папці:\n{BASE_DIR}"
    logging.critical(msg)
    show_error_box(msg)
    sys.exit(1)

MYKOLAIV_CITY_ID = "926"  # м. Миколаїв та Миколаївська територіальна громада
POLL_INTERVAL = 12        # Інтервал опитування в секундах

YELLOW_SOUND_PATH = os.path.join(BASE_DIR, "yellow.mp3")
RED_SOUND_PATH = os.path.join(BASE_DIR, "red.mp3")
CLEAR_SOUND_PATH = os.path.join(BASE_DIR, "clear.mp3")

session = requests.Session()
session.headers.update({
    "accept": "application/json",
    "Authorization": API_KEY,
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
})


def play_mp3(file_path, repeat=1):
    """Відтворює mp3 файл вказану кількість разів через Windows MCI."""
    if not os.path.exists(file_path):
        logging.warning(f"Файл звуку не знайдено: {file_path}")
        return

    try:
        winmm = ctypes.windll.winmm
        winmm.mciSendStringW("close custom_sound", None, 0, 0)

        err = winmm.mciSendStringW(
            f'open "{file_path}" type mpegvideo alias custom_sound', None, 0, 0
        )
        if err != 0:
            logging.error(f"Помилка відкриття аудіофайлу (код MCI: {err}): {file_path}")
            return

        for _ in range(repeat):
            winmm.mciSendStringW("play custom_sound wait", None, 0, 0)
            winmm.mciSendStringW("seek custom_sound to start", None, 0, 0)

        winmm.mciSendStringW("close custom_sound", None, 0, 0)
    except Exception as e:
        logging.error(f"Помилка відтворення звуку: {e}")


def show_toast(title, msg):
    """Показує беззвучне системне сповіщення Windows."""
    try:
        toast = Notification(
            app_id="Повітряна Тривога",
            title=title,
            msg=msg,
            duration="short"
        )
        toast.set_audio(audio.Silent, loop=False)
        toast.show()
    except Exception as e:
        logging.error(f"Помилка показу сповіщення: {e}")


def trigger_alert(level, reason, is_initial=False):
    """Відтворює звук, записує лог і показує сповіщення про тривогу."""
    reason_msg = f" ({reason})" if reason else ""

    if level == "Yellow":
        icon = "⚠️"
        title = "ЖОВТИЙ РІВЕНЬ ЗАГРОЗИ"
        sound = YELLOW_SOUND_PATH
        repeat = 2
    else:
        icon = "🚨"
        title = "ПОВІТРЯНА ТРИВОГА!"
        sound = RED_SOUND_PATH
        repeat = 1

    prefix = "ПОТОЧНИЙ СТАН" if is_initial else "ЗМІНА СТАНУ"
    logging.info(f"{prefix}: {title}{reason_msg}")

    play_mp3(sound, repeat=repeat)
    show_toast(
        title=f"{prefix}: {title}" if is_initial else f"{icon} {title}",
        msg=f"Тривога в м. Миколаїв!{reason_msg}"
    )


def check_alert(target_id):
    """
    Перевіряє активні тривоги виключно для вказаного ID.
    Повертає tuple: (is_active, level, reason, status_code)
    """
    url = "https://api.ukrainealarm.com/api/v3/alerts"
    try:
        res = session.get(url, timeout=10)

        if res.status_code != 200:
            return None, None, "", res.status_code

        data = res.json()
        if not data or not isinstance(data, list):
            return False, None, "", 200

        is_active = False
        highest_level = "Yellow"
        reasons = []

        for item in data:
            item_region_id = str(item.get("regionId", ""))
            for alert in item.get("activeAlerts", []):
                alert_region_id = str(alert.get("regionId") or item_region_id)
                if alert_region_id != target_id:
                    continue

                is_active = True
                levels = alert.get("activeAlertLevels", [])

                if levels:
                    for lvl in levels:
                        raw_level = lvl.get("alertLevel", "Red")
                        if raw_level not in ("Yellow", "YellowLevel"):
                            highest_level = "Red"
                        r = lvl.get("reason", "").strip()
                        if r and r not in reasons:
                            reasons.append(r)
                else:
                    highest_level = "Red"
                    r = str(alert.get("type", "")).strip()
                    if r and r not in reasons:
                        reasons.append(r)

        if is_active:
            return True, highest_level, ", ".join(reasons), 200
        return False, None, "", 200

    except requests.RequestException as e:
        logging.warning(f"Помилка з'єднання: {e}")
        return None, None, "", 0


def main():
    _mutex = ensure_single_instance()
    current_state = None
    current_level = None
    auth_error_notified = False

    logging.info(f"Моніторинг запущено для м. Миколаїв (ID: {MYKOLAIV_CITY_ID})")

    while True:
        state, level, reason, status_code = check_alert(MYKOLAIV_CITY_ID)

        if status_code == 401:
            if not auth_error_notified:
                logging.error("Помилка 401: Невірний або прострочений API-ключ!")
                show_toast("Помилка API (401)", "Невірний або прострочений ключ у файлі .env")
                auth_error_notified = True
        elif status_code not in (0, 200):
            logging.warning(f"Помилка сервера API: Код {status_code}")

        if state is not None:
            auth_error_notified = False

            if current_state is None:
                if state:
                    trigger_alert(level, reason, is_initial=True)
                else:
                    logging.info("ПОТОЧНИЙ СТАН: Спокійно (тривоги в м. Миколаїв немає)")

                current_state = state
                current_level = level

            elif state != current_state or (state and level != current_level):
                if state:
                    trigger_alert(level, reason, is_initial=False)
                else:
                    logging.info("ВІДБІЙ ПОВІТРЯНОЇ ТРИВОГИ")
                    play_mp3(CLEAR_SOUND_PATH, repeat=2)
                    show_toast("ВІДБІЙ", "Відбій повітряної тривоги в м. Миколаїв.")

                current_state = state
                current_level = level

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()