"""Send an explicitly selected local file using the platform's Studio."""
import ctypes
import logging
import os
import re
import subprocess
import time
from ctypes import wintypes
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

TIKTOK_UPLOAD = "https://www.tiktok.com/tiktokstudio/upload"
TIKTOK_CONTENT = "https://www.tiktok.com/tiktokstudio/content"
YOUTUBE_STUDIO = "https://studio.youtube.com/"
VISIBILITY = {"public": ("Everyone", "Public", "Все", "Все пользователи", "Усі", "Всі", "Для всіх"),
              "followers": ("Followers", "Подписчики", "Только подписчики", "Слідкувачі", "Підписники"),
              "friends": ("Friends", "Друзья", "Друзі"),
              "private": ("Only you", "Only me", "Только вы", "Только я", "Лише ви", "Тільки ви",
                          "Лише я", "Тільки я", "Лише мені", "Тільки мені", "Тільки ти", "Лише ти")}
TIKTOK_CONFIRM = ("Post now", "Publish now", "Опубликовать сейчас", "Опублікувати зараз")
TIKTOK_PUBLISH = ("Post", "Publish", "Опубликовать", "Опублікувати")
TIKTOK_CONTINUE = ("Continue posting?", "Continue publishing?", "Продолжить публикацию?",
                   "Продовжити публікацію?")
TIKTOK_REVIEW_LABELS = ("Content under review", "Under review", "Контент на проверке", "На проверке",
                        "Контент на перевірці", "На перевірці")
TIKTOK_REVIEW_NOTE = "TikTok принял ролик. Контент на верификации, ожидаем решения Studio."
BRANDS = {"own": ("Your brand", "Ваш бренд", "Свой бренд", "Свій бренд", "Твій бренд"),
          "partner": ("Branded content", "Брендированный контент", "Брендований контент")}
YOUTUBE_VISIBILITY = {
    "private": ("Private", "Приватный", "Ограниченный доступ", "Приватне"),
    "unlisted": ("Unlisted", "Доступ по ссылке", "По ссылке", "Не для всіх"),
    "public": ("Public", "Открытый доступ", "Публичный", "Для всіх"),
}
YOUTUBE_UPLOAD_PENDING = re.compile(
    r"^(?:(?:Uploading|Загрузка|Завантаження|Завантажується|Загружается)\s*[:…]?\s*(?:\d{1,2}\s*%|\.{3}|…|$)"
    r"|Upload pending|Waiting to upload|Ожидает загрузки|У стані очікування|Очікує завантаження"
    r"|Триває завантаження|Processing SD|Обрабатывается версия SD)", re.I)


class LoginRequired(ValueError):
    pass


class ProfileBusy(ValueError):
    pass


class UploadFormUnavailable(ValueError):
    pass


class UploadRejected(ValueError):
    pass


class TikTokReviewPending(Exception):
    pass


class TikTokConfirmationPending(Exception):
    pass


class LoginWindow:
    def __init__(self, process):
        self.process = process
        self.started = time.monotonic()

    def is_open(self):
        if self.process.poll() is not None:
            return False
        if time.monotonic() - self.started < 4:
            return True
        # Chromium may keep its process alive after the last window closes.
        user32 = ctypes.windll.user32
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
        user32.IsWindowVisible.argtypes = (wintypes.HWND,)
        user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        found = False

        @callback_type
        def examine(handle, _):
            nonlocal found
            if user32.IsWindowVisible(handle):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
                if pid.value == self.process.pid:
                    window_class = ctypes.create_unicode_buffer(64)
                    user32.GetClassNameW(handle, window_class, len(window_class))
                    if window_class.value == "Chrome_WidgetWin_1":
                        found = True
                        return False
            return True

        user32.EnumWindows(examine, 0)
        return found


def installed_browser():
    browser_paths = (("Google", "Chrome", "chrome.exe"), ("Microsoft", "Edge", "msedge.exe"))
    for company, product, executable in browser_paths:
        for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            path = Path(os.environ.get(root, "")) / company / product / "Application" / executable
            if path.is_absolute() and path.is_file():
                return path
    raise ValueError("Для публикации через Studio нужен Chrome или Microsoft Edge.")


def login(profile, url):
    browser = installed_browser()
    profile.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen([str(browser), f"--user-data-dir={profile}", "--no-first-run",
                                "--disable-background-mode", "--new-window", url])
    return LoginWindow(process)


def launch_profile(playwright, profile, background=False):
    flags = ["--disable-background-mode"]
    if background:
        # Without an initial URL, Chromium cannot forward a blank tab to a running window.
        flags.extend(("--headless", "--no-startup-window", "--remote-debugging-pipe",
                      "--no-first-run", "--no-default-browser-check", f"--user-data-dir={profile}"))
    for attempt in range(3):
        try:
            return playwright.chromium.launch_persistent_context(
                profile, executable_path=installed_browser(), headless=background, no_viewport=True,
                timeout=15000, args=flags, ignore_default_args=background)
        except BrowserError as error:
            detail = str(error).lower()
            if not any(marker in detail for marker in ("processsingleton", "profile in use", "opening in existing browser session")):
                raise
            if attempt == 2:
                raise ProfileBusy("Окно входа всё ещё использует профиль. Закройте окна, открытые из «Кадра», "
                                  "и нажмите «Проверить вход».") from error
            time.sleep(.65)


def close_profile(context):
    try:
        context.close()
    except (BrowserError, OSError) as error:
        logging.debug("Could not close Studio browser: %s", type(error).__name__)


def check_session(profile, platform):
    with sync_playwright() as playwright:
        context = launch_profile(playwright, profile, background=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if platform == "youtube":
                youtube_channel(page)
                youtube_upload_input(page)
            else:
                tiktok_uploader(page)
        finally:
            close_profile(context)


def names(values):
    return re.compile(r"^(?:" + "|".join(re.escape(value) for value in values) + r")$", re.I)


def optional_button(page, *labels):
    button = page.get_by_role("button", name=names(labels)).filter(visible=True)
    if button.count() == 1:
        button.click(timeout=3500)


def matching_text(page, labels):
    return page.get_by_text(names(labels)).filter(visible=True)


def dismiss_tiktok_tour(page):
    overlay = page.locator('#react-joyride-portal [data-test-id="overlay"], '
                           '#react-joyride-portal [data-testid="overlay"], .react-joyride__overlay').filter(visible=True)
    tour = page.locator('#react-joyride-portal, [id^="react-joyride-step-"], .react-joyride__tooltip')
    known_tip = page.get_by_text("Додано нові функції редагування", exact=True).filter(visible=True)
    known_button = page.get_by_role("button", name="Зрозуміло", exact=True).filter(visible=True)
    dismiss = tour.locator('button[data-action="skip"], button[data-action="close"], '
                           'button[data-test-id="button-skip"], button[data-test-id="button-close"], '
                           'button[data-testid="button-skip"], button[data-testid="button-close"]').filter(visible=True)
    next_step = tour.get_by_role("button", name=names((
        "Skip", "Skip tour", "Close", "Next", "Got it", "Done",
        "Пропустить", "Закрыть", "Далее", "Понятно", "Готово",
        "Пропустити", "Закрити", "Далі", "Зрозуміло", "Готово",
    ))).filter(visible=True)
    blocker = overlay.or_(tour.locator('[role="alertdialog"]').filter(visible=True)).or_(known_tip)
    message = "TikTok Studio показала подсказку поверх формы. Закройте её в окне входа TikTok перед повторной отправкой."
    for _ in range(6):
        if not blocker.count():
            return
        primary = next_step.or_(known_button) if known_tip.count() else next_step
        control = dismiss if dismiss.count() else primary
        try:
            control.first.click(timeout=7000)
            try:
                blocker.first.wait_for(state="hidden", timeout=700)
            except BrowserTimeout:
                continue
        except BrowserTimeout as error:
            if blocker.count():
                raise ValueError(message) from error
            return
    if blocker.count():
        raise ValueError(message)


def set_visibility(page, privacy):
    values = tuple(label for group in VISIBILITY.values() for label in group)
    heading = matching_text(page, ("Who can watch this post", "Who can view this post", "Кто может видеть эту публикацию",
                                  "Хто може бачити цю публікацію"))
    combobox = page.get_by_role("combobox").filter(has_text=names(values), visible=True)
    trigger = combobox if combobox.count() == 1 else matching_text(page, values)
    if heading.count() == 1 and combobox.count() != 1:
        following = heading.locator("xpath=following::*").and_(trigger)
        if following.count():
            trigger = following
    current = trigger.first
    current.wait_for(timeout=8000)
    match = names(VISIBILITY[privacy])
    if match.fullmatch(" ".join(current.inner_text().split())):
        return
    current.click()
    option_name = re.compile(match.pattern.removesuffix("$") + r"(?:$|\s)", re.I)
    option = (page.get_by_role("option", name=option_name)
              .or_(page.get_by_role("menuitem", name=option_name))).filter(visible=True)
    try:
        text_option = matching_text(page, VISIBILITY[privacy])
        if privacy == "followers":
            alternative = matching_text(page, VISIBILITY["private"])
            option.or_(text_option).or_(alternative).first.wait_for(timeout=12000)
            if not option.or_(text_option).count() and alternative.count():
                raise ValueError("В меню этого аккаунта нет доступа «Подписчики». "
                                 "Нажмите «Изменить…» в очереди и выберите доступный вариант: "
                                 "«Все», «Друзья» или «Только я».")
        option.or_(text_option).first.wait_for(timeout=12000)
        choice = option if option.count() == 1 else text_option
        if choice.count() != 1:
            raise ValueError("TikTok Studio показала несколько одинаковых пунктов доступа.")
        choice.click(timeout=12000)
        current.filter(has_text=match).wait_for(timeout=15000)
        if not match.fullmatch(" ".join(current.inner_text().split())):
            raise ValueError("Выбранный доступ не совпадает со значением в поле TikTok Studio.")
    except BrowserTimeout as error:
        shown = ", ".join(dict.fromkeys(" ".join(text.split()) for text in matching_text(page, values).all_inner_texts()))
        raise ValueError(f"TikTok Studio не подтвердила доступ «{VISIBILITY[privacy][0]}». "
                         f"На экране: {shown or 'варианты не распознаны'}.") from error


def enable_disclosure(page, labels):
    label = matching_text(page, labels)
    semantic = "[role=switch], input[type=checkbox]"
    wrappers = ('[data-testid*="switch" i], [data-test-id*="switch" i], '
                '[class*="switch" i][tabindex], button[class*="switch" i], '
                '[class*="Switch__content" i], [class*="Switch__root" i], [class*="Switch__switch" i]')
    region = label.locator("xpath=ancestor-or-self::*[.//*[@role='switch' or "
                           "self::input[@type='checkbox'] or "
                           "contains(translate(concat(@class,@data-testid,@data-test-id),"
                           "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'switch')]][1]")
    try:
        label.wait_for(timeout=12000)
    except BrowserTimeout as error:
        raise ValueError("Не найдена надпись отметки о содержании в TikTok Studio.") from error
    toggle = region.locator('.Switch__content, [data-part="control"][data-state]').filter(visible=True)
    if not toggle.count():
        toggle = region.locator(semantic).filter(visible=True)
    if not toggle.count():
        toggle = region.locator(wrappers).filter(visible=True)
        if toggle.count() > 1:
            toggle = toggle.filter(has=page.locator(semantic + ", " + wrappers))
    if not toggle.count():
        toggle = region.locator("label").filter(has=page.locator('input[type=checkbox]')).filter(visible=True)
    if not toggle.count():
        raise ValueError("Надпись найдена, но рядом с ней не распознан переключатель TikTok.")
    if toggle.count() != 1:
        raise ValueError("TikTok Studio показала несколько переключателей рядом с отметкой о содержании.")
    enabled = ('[aria-checked="true"], [aria-pressed="true"], [data-state="checked"], '
               '[data-state="on"], input:checked, [class*="Switch__checked" i], [class*="Switch--checked" i]')
    checked = toggle.and_(page.locator(enabled)).or_(toggle.locator(enabled))
    confirm_labels = ("Turn on", "Включить", "Увімкнути", "Увімкнути позначку")
    dialog = page.get_by_role("dialog").filter(visible=True)
    dialog_button = dialog.get_by_role("button", name=names(confirm_labels)).filter(visible=True)
    confirmation = dialog_button.or_(page.get_by_role("button", name=names(confirm_labels))
                                    .filter(visible=True))
    try:
        if not checked.count():
            toggle.click(timeout=12000)
            checked.or_(confirmation).first.wait_for(state="attached", timeout=12000)
            if confirmation.count() == 1:
                confirmation.click(timeout=12000)
                confirmation.wait_for(state="hidden", timeout=12000)
        checked.first.wait_for(state="attached", timeout=12000)
    except BrowserTimeout as error:
        raise ValueError("Переключатель найден, но TikTok Studio не подтвердила включение отметки.") from error


def expand_tiktok_settings(page):
    labels = ("Show more", "Показать больше", "Показати більше")
    button = page.get_by_role("button", name=names(labels)).filter(visible=True)
    control = button if button.count() else matching_text(page, labels)
    if control.count() == 1:
        control.click(timeout=12000)
        control.wait_for(state="hidden", timeout=12000)


def select_tiktok_brand(page, brand, privacy=None):
    label = matching_text(page, BRANDS[brand])
    option = label.locator("xpath=ancestor-or-self::*[.//input[@type='checkbox']][1]")
    checkbox = option.locator('input[type="checkbox"]')
    try:
        label.wait_for(timeout=12000)
        checkbox.wait_for(state="attached", timeout=12000)
        if not checkbox.is_enabled():
            access = f" при выбранном доступе «{VISIBILITY[privacy][-1]}»" if privacy else ""
            raise ValueError(f"TikTok Studio отключила вариант «{BRANDS[brand][-1]}»{access}. "
                             "Выберите совместимые параметры в задании.")
        if not checkbox.is_checked():
            clickable = option.and_(page.locator("label")).or_(
                option.locator("label").filter(has=page.locator('input[type="checkbox"]')))
            (clickable if clickable.count() == 1 else label).click(timeout=12000)
        checkbox.and_(page.locator("input:checked")).wait_for(state="attached", timeout=12000)
    except BrowserTimeout as error:
        raise ValueError(f"TikTok Studio не подтвердила тип рекламы «{BRANDS[brand][-1]}».") from error


def tiktok_uploader(page, timeout=30000):
    page.goto(TIKTOK_UPLOAD, wait_until="domcontentloaded", timeout=45000)

    def studio_page(address):
        url = urlsplit(address)
        return url.hostname in ("www.tiktok.com", "tiktok.com") and url.path.rstrip("/").endswith("/tiktokstudio/upload")

    try:
        page.wait_for_url(studio_page, timeout=10000)
    except BrowserTimeout as error:
        if urlsplit(page.url).path.startswith(("/login", "/passport/")):
            raise LoginRequired("Войдите в TikTok в окне, открытом из «Кадра», и закройте его.") from error
        raise ValueError("TikTok Studio не открыл страницу загрузки. Откройте вход в «Кадре» и проверьте Studio в браузере.") from error
    optional_button(page, "Decline optional cookies", "Отклонить необязательные файлы cookie",
                    "Відхилити необов’язкові файли cookie")
    uploader = page.locator('input[type="file"]').first
    try:
        uploader.wait_for(state="attached", timeout=timeout)
    except BrowserTimeout as error:
        if urlsplit(page.url).path.startswith(("/login", "/passport/")):
            raise LoginRequired("TikTok запросил вход. Войдите через «Кадр» и закройте окно браузера.") from error
        raise ValueError("TikTok Studio открылся без поля загрузки. Проверьте доступ к загрузке в окне входа.") from error
    return uploader


def tiktok_listing_ids(caption):
    return caption.evaluate_all(r"""elements => {
        const matches = new Set();
        for (const element of elements) {
            for (let node = element; node && node !== document.body; node = node.parentElement) {
                const links = [...node.querySelectorAll('a[href*="/video/"]')];
                if (node.matches('a[href*="/video/"]')) links.push(node);
                const ids = new Set(links.map(link => {
                    const url = new URL(link.href);
                    if (url.hostname !== 'www.tiktok.com' && url.hostname !== 'tiktok.com') return '';
                    return url.pathname.match(/^\/@[^/]+\/video\/(\d+)(?:\/|$)/)?.[1] || '';
                }).filter(Boolean));
                if (!ids.size) continue;
                if (ids.size === 1) matches.add([...ids][0]);
                break;
            }
        }
        return [...matches];
    }""")


def post_tiktok(page, path, job, report, receipt=lambda _id: None, handoff=lambda: None):
    """Interact with visible upload controls and verify a listing after submission."""
    page.set_default_timeout(12000)
    report("Открываем форму загрузки TikTok Studio…")
    uploader = tiktok_uploader(page)
    report("Загружаем файл и ждём форму описания TikTok…")
    uploader.set_input_files(str(path))
    editor = page.locator('[contenteditable="true"]').filter(visible=True).first
    editor.wait_for(timeout=90000)
    about = " ".join((job.get("description") or "").splitlines()).strip()
    caption = " · ".join(text for text in (job["title"], about) if text)
    report("Закрываем подсказку и заполняем описание TikTok…")
    dismiss_tiktok_tour(page)
    editor.click()
    editor.press("Control+a")
    page.keyboard.insert_text(caption)
    # Move focus away from caption suggestions before looking for the settings.
    editor.press("Tab")
    if " ".join(editor.inner_text().split()) != " ".join(caption.split()):
        raise ValueError("TikTok Studio не сохранила указанное описание ролика.")
    report("Настраиваем доступ к ролику в TikTok…")
    dismiss_tiktok_tour(page)
    set_visibility(page, job["privacy"])
    if job.get("synthetic") or job.get("brand"):
        report("Открываем дополнительные параметры TikTok…")
        expand_tiktok_settings(page)
    if job.get("synthetic"):
        report("Устанавливаем отметку об ИИ-контенте в TikTok…")
        enable_disclosure(page, ("AI-generated content", "Контент, созданный ИИ", "Контент, созданный с помощью ИИ",
                                 "Контент, створений ШІ", "Контент, створений за допомогою ШІ",
                                 "Контент, згенерований ШІ", "Контент, згенерований за допомогою ШІ",
                                 "Створений ШІ контент", "Згенерований ШІ контент"))
    if job.get("brand"):
        report("Включаем раскрытие рекламного контента в TikTok…")
        enable_disclosure(page, ("Disclose post content", "Раскрытие информации о контенте",
                                 "Розкриття інформації про контент", "Додати позначку про тип контенту публікації"))
        report("Выбираем тип рекламного контента в TikTok…")
        select_tiktok_brand(page, job["brand"], job["privacy"])
    post = page.get_by_role("button", name=names(TIKTOK_PUBLISH)).filter(visible=True)
    report("Ждём готовности кнопки публикации TikTok…")
    dismiss_tiktok_tour(page)
    set_visibility(page, job["privacy"])
    post.click(trial=True, timeout=480000)
    handoff()
    post.click(timeout=15000)
    report("Проверяем подтверждение публикации TikTok…")
    confirm_tiktok_submission(page)
    return confirm_tiktok_post(page, job, receipt)


def confirm_tiktok_submission(page):
    headings = matching_text(page, TIKTOK_CONTINUE)
    buttons = page.get_by_role("button", name=names(TIKTOK_CONFIRM)).filter(visible=True)
    dialog_buttons = headings.locator("xpath=ancestor::*[.//button or .//*[@role='button']][1]").get_by_role(
        "button", name=names(TIKTOK_PUBLISH)).filter(visible=True)
    confirmation = buttons.or_(dialog_buttons)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if urlsplit(page.url).path.rstrip("/") == "/tiktokstudio/content":
            return
        if confirmation.count() == 1:
            confirmation.click(timeout=10000)
            confirmation.wait_for(state="hidden", timeout=15000)
        else:
            page.wait_for_timeout(300)
    raise BrowserTimeout("TikTok Studio did not open the content listing.")


def confirm_tiktok_post(page, job, receipt):
    reference = ""
    for attempt in range(2):
        try:
            if attempt:
                page.wait_for_timeout(2500)
                page.reload(wait_until="domcontentloaded", timeout=45000)
            result, current = read_tiktok_listing(page, dict(job, remote_id=reference), timeout=16000,
                                                  wait_for_title=not reference)
        except BrowserTimeout:
            continue
        if current and current != reference:
            reference = current
            receipt(reference)
        if result == "found":
            return reference
        if result == "reviewing":
            raise TikTokReviewPending(reference)
        if result == "ambiguous":
            break
    raise TikTokConfirmationPending(reference)


def select_youtube_radio(radio, message):
    selected = '[aria-checked="true"], [data-state="checked"], [checked]:not([checked="false"]), input:checked'
    try:
        radio.wait_for(timeout=8000)
    except BrowserTimeout as error:
        raise ValueError(f"{message} Кнопка ответа не появилась.") from error
    checked = radio.and_(radio.page.locator(selected)).or_(radio.locator(selected))
    if checked.count():
        return
    try:
        radio.click(timeout=8000)
    except BrowserTimeout as error:
        raise ValueError(f"{message} Кнопка ответа недоступна для нажатия.") from error
    try:
        checked.first.wait_for(state="attached", timeout=8000)
    except BrowserTimeout as error:
        raise ValueError(f"{message} Studio не показала, что ответ выбран.") from error


def youtube_disclosures(wizard, job, report):
    labels = ("Show more", "Показать больше", "Показать ещё", "Развернуть", "Показати більше")
    more = wizard.get_by_role("button", name=names(labels)).filter(visible=True)
    if not more.count():
        more = matching_text(wizard, labels)
    collapse = names(("Show less", "Свернуть", "Показать меньше", "Показати менше"))
    ai_heading = matching_text(wizard, ("Використання ШІ", "Изменённый контент", "Измененный контент",
                                        "Использование ИИ", "Altered content", "Use of AI"))
    if more.count() == 1 and not ai_heading.count():
        report("Раскрываем «Показати більше» в YouTube Studio…")
        more.click(timeout=12000)
        try:
            ai_heading.or_(wizard.get_by_text(collapse).filter(visible=True)).first.wait_for(timeout=2000)
        except BrowserTimeout:
            if more.count() and more.get_attribute("aria-expanded") == "false":
                raise ValueError("YouTube Studio оставила дополнительные параметры закрытыми.")
    synthetic = job.get("synthetic", False)
    yes = ("Да, ИИ использовался", "Yes", "Да", "Так")
    no = ("No", "Нет", "Ні")
    selector = "tp-yt-paper-radio-button, ytcp-radio-button, ytcp-ve-radio-button, [role=radio], input[type=radio], label"
    controls = wizard.locator(selector).filter(visible=True)
    answer = names(yes if synthetic else no)
    candidates = (wizard.get_by_role("radio", name=answer)
                  .or_(controls.filter(has_text=answer))
                  .or_(wizard.get_by_text(answer).locator("xpath=ancestor-or-self::*[self::tp-yt-paper-radio-button "
                      "or self::ytcp-radio-button or self::ytcp-ve-radio-button or self::label or @role='radio'][1]"))).filter(visible=True)
    choice = candidates
    if ai_heading.count():
        sections = ai_heading.locator("xpath=ancestor::*")
        # Work from the heading outwards. Some layouts wrap the title separately from its options.
        choice = wizard.locator(selector).filter(visible=True).and_(candidates)
        for index in reversed(range(sections.count())):
            scoped = sections.nth(index).locator(selector).and_(choice)
            if scoped.count() == 1:
                choice = scoped
                break
    if choice.count() > 1:
        labeled = choice.and_(wizard.locator("label").filter(has=wizard.locator("input[type=radio]")))
        if labeled.count() == 1:
            choice = labeled
    if choice.count() > 1:
        raise ValueError("YouTube Studio показала несколько вариантов ответа об ИИ. Выберите ответ в открытом окне.")
    if not choice.count() and synthetic:
        choice = (wizard.get_by_role("radio", name=names(yes))
                  .or_(controls.filter(has_text=names(yes))).filter(visible=True))
    if choice.count() or synthetic or ai_heading.count():
        report("Указываем использование ИИ в YouTube Studio…")
        select_youtube_radio(choice, "Не удалось выбрать ответ в разделе об использовании ИИ.")

    promotion = job.get("paid", False)
    label = re.compile(r"^(?:Yes,.*paid promotion|Да,.*платн|Так,.*пряму рекламу)" if promotion else
                       r"^(?:No,.*paid promotion|Нет,.*платн|Ні,.*прямої реклами)", re.I)
    radio = wizard.get_by_role("radio", name=label).or_(controls.filter(has_text=label)).filter(visible=True)
    if radio.count():
        report("Указываем наличие прямой рекламы в YouTube Studio…")
        select_youtube_radio(radio, "Не удалось выбрать ответ о прямой рекламе.")
    elif promotion:
        report("Отмечаем платное продвижение в YouTube Studio…")
        paid = wizard.get_by_role("checkbox", name=re.compile(r"платн|paid promotion|просування|реклам", re.I)).filter(visible=True)
        if paid.get_attribute("aria-checked") != "true":
            paid.click()
            optional_button(wizard.page, "Подтвердить", "Підтвердити", "Confirm", "OK", "ОК")
        if paid.get_attribute("aria-checked") != "true":
            raise ValueError("Не удалось подтвердить отметку о продвижении в YouTube Studio.")


def youtube_video_id(href):
    url = urlsplit(href or "")
    if url.hostname == "youtu.be":
        video_id = url.path.strip("/")
    elif url.hostname in {"www.youtube.com", "youtube.com"}:
        video_id = parse_qs(url.query).get("v", [""])[0] or url.path.removeprefix("/shorts/")
    else:
        video_id = ""
    return video_id if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else ""


def youtube_video_link(container):
    links = container.locator('a[href], #video-url input, input#video-url').evaluate_all(
        "nodes => nodes.map(node => node.href || node.value)")
    ids = {identifier for href in links if (identifier := youtube_video_id(href))}
    return ids.pop() if len(ids) == 1 else ""


def open_youtube_studio(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    if urlsplit(page.url).hostname != "studio.youtube.com":
        return
    # The browser compatibility page offers a first-party link to continue to Studio.
    link = page.locator('a[href*="approve_browser_access"]').filter(visible=True).first
    if not link.count():
        return
    target = urljoin(page.url, link.get_attribute("href"))
    address = urlsplit(target)
    if (address.scheme != "https" or address.netloc.lower() != "studio.youtube.com"
            or "approve_browser_access" not in parse_qs(address.query, keep_blank_values=True)):
        raise ValueError("YouTube Studio предложил неожиданный адрес для продолжения. Проверьте Studio в окне входа.")
    page.goto(target, wait_until="domcontentloaded", timeout=45000)
    if urlsplit(page.url).hostname == "studio.youtube.com" and link.count():
        raise ValueError("YouTube Studio снова показал предупреждение о браузере. Проверьте доступ в окне входа.")


def youtube_auth_dialog(page):
    host = page.locator("ytcp-auth-confirmation-dialog")
    return host.filter(visible=True).or_(host.locator("tp-yt-paper-dialog, [role=dialog]").filter(visible=True))


def wait_youtube_authorization(page, report, timeout=180):
    challenge = youtube_auth_dialog(page)

    def blocked():
        return urlsplit(page.url).hostname == "accounts.google.com" or bool(challenge.count())

    if not blocked():
        return False
    if report is None:
        raise LoginRequired("Google просит подтвердить личность для загрузки. Откройте «Войти в YouTube», "
                            "выберите «Создать → Добавить видео» и завершите проверку Google.")
    report("Google просит подтвердить вход. Завершите проверку в открытом окне YouTube…")
    deadline = time.monotonic() + timeout
    while blocked():
        if time.monotonic() >= deadline:
            raise LoginRequired("Google не завершил проверку входа. Откройте «Войти в YouTube» "
                                "и подтвердите вход в YouTube Studio.")
        page.wait_for_timeout(500)
    return True


def youtube_channel(page, report=None):
    open_youtube_studio(page, YOUTUBE_STUDIO)
    if report is not None:
        wait_youtube_authorization(page, report)
    try:
        channel = page.wait_for_function(
            r"""() => location.hostname === 'studio.youtube.com' &&
                  (location.pathname.match(/^\/channel\/(UC[\w-]{22})(?:\/|$)/)?.[1] ||
                   Array.from(document.querySelectorAll('a[href]'), a => {
                       const url = new URL(a.href, location.href);
                       return url.hostname === location.hostname &&
                           url.pathname.match(/^\/channel\/(UC[\w-]{22})(?:\/|$)/)?.[1];
                   }).find(Boolean))""", polling=350, timeout=16000).json_value()
    except BrowserTimeout as error:
        if urlsplit(page.url).hostname == "accounts.google.com":
            raise LoginRequired("Войдите в Google через «Кадр» и откройте YouTube Studio в этом же окне.") from error
        raise ValueError("YouTube Studio не показал канал. Выберите или создайте канал в окне входа «Кадра».") from error
    return channel


def youtube_upload_input(page, report=None):
    wizard = page.locator("ytcp-uploads-dialog")
    uploader = wizard.locator('ytcp-uploads-file-picker input[type="file"]')
    legacy_uploader = wizard.locator('input[type="file"]')
    challenge = youtube_auth_dialog(page)
    header = page.locator("ytcp-button.ytcpAppHeaderCreateIcon button").filter(visible=True)
    create = page.get_by_role("button", name=names(("Create", "Создать", "Створити"))).filter(visible=True)
    upload_labels = names(("Upload videos", "Upload video", "Загрузить видео", "Добавить видео",
                           "Завантажити відео", "Додати відео", "Subir vídeos", "Subir videos",
                           "Importer des vidéos", "Videos hochladen"))
    header_menu = page.locator("ytcp-text-menu.ytcpAppHeaderCreationMenu")
    header_option = header_menu.get_by_role("menuitem", name=upload_labels).filter(visible=True)
    menu = page.get_by_role("menuitem", name=upload_labels).filter(visible=True)
    button = page.get_by_role("button", name=upload_labels).filter(visible=True)

    def ready():
        return legacy_uploader.count() and (wizard.filter(visible=True).count()
                                           or wizard.locator("tp-yt-paper-dialog").filter(visible=True).count())

    def selected_file_input():
        preferred = uploader if uploader.count() else legacy_uploader
        if preferred.count() != 1:
            raise UploadFormUnavailable("YouTube Studio показала несколько полей выбора файла. Ролик не отправлен.")
        return preferred

    reason = "YouTube Studio не показала форму выбора видео. Ролик не отправлен."
    for attempt in range(2):
        wait_youtube_authorization(page, report)
        if ready():
            return selected_file_input()
        if report:
            report("Открываем форму загрузки через «Создать» в YouTube Studio…")
        try:
            if not menu.count():
                reason = "В YouTube Studio не появилась кнопка добавления видео. Ролик не отправлен."
                if header.count() or create.count() or not button.count():
                    header.or_(create).or_(button).first.wait_for(timeout=25000)
                opener = header if header.count() else create
                if opener.count() == 1:
                    opener.click()
            reason = "В меню «Создать» YouTube Studio не появился пункт загрузки видео. Ролик не отправлен."
            if not menu.count() and not ready():
                try:
                    menu.wait_for(timeout=3500)
                except BrowserTimeout:
                    wait_youtube_authorization(page, report)
            if not ready():
                option = header_option if header_option.count() else menu if menu.count() else button
                if option.count() > 1:
                    raise UploadFormUnavailable("В YouTube Studio открыто несколько форм загрузки. Ролик не отправлен.")
                option.click()
            reason = "YouTube Studio не показала форму выбора видео. Ролик не отправлен."
            legacy_uploader.or_(challenge).first.wait_for(state="attached", timeout=45000)
            authorized = wait_youtube_authorization(page, report)
            if authorized and not ready():
                continue
            return selected_file_input()
        except BrowserTimeout as error:
            if attempt == 0 and wait_youtube_authorization(page, report):
                continue
            raise UploadFormUnavailable(reason) from error
    raise UploadFormUnavailable(reason)


def youtube_edit_has_visibility(page, video_id, privacy, timeout):
    path = f"/video/{video_id}/edit"
    try:
        open_youtube_studio(page, YOUTUBE_STUDIO.rstrip("/") + path)
        address = urlsplit(page.url)
        if address.hostname != "studio.youtube.com" or address.path.rstrip("/") != path:
            return False
        card = page.locator("ytcp-video-metadata-visibility")
        card.get_by_text(names(YOUTUBE_VISIBILITY[privacy])).first.wait_for(timeout=timeout)
    except BrowserError:
        return False
    return not youtube_unfinished(page).count()


def confirm_youtube_listing(page, channel, video_id, job):
    privacy = job["privacy"]
    shorts = job.get("shorts")
    tabs = ("short", "upload") if shorts else ("upload", "short")
    link = page.locator(f'a[href*="/video/{video_id}/edit"]')
    rows = page.locator("ytcp-video-row")
    row = rows.filter(has=link).first
    named = rows.filter(has=page.get_by_text(job["title"], exact=True))
    still_uploading = row.or_(named).filter(has=youtube_unfinished(page))
    labels = YOUTUBE_VISIBILITY[privacy]
    metadata = ",".join(f'[aria-label="{label}" i], [title="{label}" i]' for label in labels)
    ready = row.filter(has_not=youtube_unfinished(page))
    state = ready.get_by_text(names(labels)).or_(ready.locator(metadata)).filter(visible=True).first
    unfinished = False
    for index, tab in enumerate((*tabs, tabs[0])):
        open_youtube_studio(page, f"{YOUTUBE_STUDIO}channel/{channel}/videos/{tab}")
        try:
            state.wait_for(timeout=9500)
            return video_id
        except BrowserTimeout:
            if still_uploading.count():
                unfinished = True
                continue
            # The listing can stay stale after Studio closes the upload form.
            if not unfinished and index != 1 and youtube_edit_has_visibility(page, video_id, privacy, timeout=10000):
                return video_id
    if unfinished:
        raise ValueError("YouTube Studio показывает незавершённую загрузку или черновик.")
    raise ValueError("Ролик пока не найден в списке YouTube Studio с выбранным доступом. "
                     "Проверьте, завершилось ли сохранение, перед повторной отправкой.")


def youtube_draft_button(row):
    return row.get_by_role("button", name=names(("Edit draft", "Редактировать черновик", "Изменить черновик",
                                                "Редагувати чернетку", "Змінити чернетку"))).filter(visible=True)


def youtube_unfinished(container):
    return (container.get_by_text(YOUTUBE_UPLOAD_PENDING).filter(visible=True)
            .or_(youtube_draft_button(container)).or_(matching_text(container, ("Draft", "Черновик", "Чернетка"))))


def find_youtube_job(page, channel, job):
    reference = job.get("remote_id") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", reference):
        reference = ""
    tabs = ("short", "upload") if job.get("shorts") else ("upload", "short")
    matches = []
    for tab in tabs:
        url = f"{YOUTUBE_STUDIO}channel/{channel}/videos/{tab}"
        open_youtube_studio(page, url)
        rows = page.locator("ytcp-video-row").filter(visible=True)
        empty = matching_text(page, ("No content", "No videos", "No videos yet", "No videos found", "No Shorts",
                                     "Нет видео", "Нет контента", "Видео не найдены", "Немає відео",
                                     "Відео не знайдено", "Тут відображатиметься ваш контент"))
        rows.or_(empty).first.wait_for(timeout=14000)
        title = page.get_by_text(job["title"], exact=True)
        matched = rows.filter(has=title)
        if reference:
            identified = rows.filter(has=page.locator(f'a[href*="/video/{reference}/edit"]'))
            if identified.count() == 1:
                return youtube_job_state(identified.first, job, reference), reference, url
            # Draft rows can omit the edit link. Only use their title to surface them, not to confirm publication.
            matched = matched.filter(has=youtube_draft_button(page))
        for index in range(matched.count()):
            row = matched.nth(index)
            href = row.locator('a[href*="/video/"][href*="/edit"]').first
            path = urlsplit(href.get_attribute("href") or "").path if href.count() else ""
            match = re.fullmatch(r"/video/([A-Za-z0-9_-]{11})/edit/?", path)
            video_id = match[1] if match else ""
            matches.append((youtube_job_state(row, job, video_id), video_id, url))
    if len(matches) == 1:
        return matches[0]
    return ("ambiguous" if matches else "missing"), reference, ""


def youtube_job_state(row, job, video_id):
    if row.get_by_text(YOUTUBE_UPLOAD_PENDING).filter(visible=True).count():
        return "uploading"
    if youtube_draft_button(row).count() or matching_text(row, ("Draft", "Черновик", "Чернетка")).count():
        return "draft"
    labels = YOUTUBE_VISIBILITY[job["privacy"]]
    metadata = ",".join(f'[aria-label="{label}" i], [title="{label}" i]' for label in labels)
    if video_id and matching_text(row, labels).or_(row.locator(metadata).filter(visible=True)).count():
        return "found"
    return "uncertain"


def find_tiktok_job(page, job):
    result, reference = "uncertain", job.get("remote_id") or ""
    for attempt in range(2):
        if attempt:
            page.wait_for_timeout(2000)
        page.goto(TIKTOK_CONTENT, wait_until="domcontentloaded", timeout=45000)
        try:
            result, reference = read_tiktok_listing(page, dict(job, remote_id=reference), timeout=15000)
        except BrowserTimeout:
            continue
        if result in {"found", "ambiguous", "reviewing"}:
            return result, reference
    return ("uncertain" if reference and result == "missing" else result), reference


def read_tiktok_listing(page, job, timeout, wait_for_title=False):
    address = urlsplit(page.url)
    if address.hostname not in {"www.tiktok.com", "tiktok.com"} or address.path.rstrip("/") != "/tiktokstudio/content":
        raise LoginRequired("Откройте вход в TikTok и проверьте, что доступны публикации в Studio.")
    links = page.locator('a[href*="/video/"]').filter(visible=True)
    empty = matching_text(page, ("No posts", "No content", "No posts yet", "No videos", "Нет публикаций",
                                 "Пока нет публикаций", "Нет видео", "Здесь пока пусто", "Тут поки порожньо",
                                 "Поки що немає публікацій"))
    badge = matching_text(page, TIKTOK_REVIEW_LABELS)
    links.or_(empty).or_(badge).first.wait_for(timeout=timeout)
    reference = job.get("remote_id") or ""
    if not re.fullmatch(r"\d{15,25}", reference):
        title = re.escape(" ".join(job["title"].split()))
        caption = page.get_by_text(re.compile(rf"^{title}(?:$|\s*·|\s*…|\s*\.\.\.)")).filter(visible=True)
        if wait_for_title:
            caption.first.wait_for(timeout=timeout)
        if caption.count() == 1:
            row = caption.locator("xpath=ancestor::*[self::tr or @role='row' or self::article][1]")
            if row.filter(has=badge).count() == 1:
                row_ids = tiktok_listing_ids(row.locator("a[href*='/video/']"))
                return "reviewing", row_ids[0] if len(row_ids) == 1 else ""
        matches = tiktok_listing_ids(caption)
        if len(matches) > 1:
            return "ambiguous", ""
        reference = matches[0] if matches else ""
        if caption.count() and not reference:
            return "uncertain", ""
        # Older captions could retain only their description. Treat that match as uncertain.
        description = (job.get("description") or "").strip()
        if not reference and description and page.get_by_text(description, exact=False).filter(visible=True).count():
            return "uncertain", ""
    if not reference:
        return "missing", ""
    link = page.locator(f'a[href$="/video/{reference}"], a[href$="/video/{reference}/"], '
                        f'a[href*="/video/{reference}?"], a[href*="/video/{reference}/?"]').filter(visible=True).first
    if not link.count():
        return "missing", reference
    if link.locator("xpath=ancestor::*[self::tr or @role='row' or self::article][1]").filter(has=badge).count():
        return "reviewing", reference
    labels = VISIBILITY[job["privacy"]] + (("Private", "Только мне", "Only you can view")
                                           if job["privacy"] == "private" else ())
    matches = link.evaluate(r"""(link, labels) => {
        for (let node = link; node && node !== document.body; node = node.parentElement) {
            const ids = new Set([...node.querySelectorAll('a[href*="/video/"]')].map(a => a.pathname.match(/\/video\/(\d+)/)?.[1]).filter(Boolean));
            if (ids.size > 1) return false;
            const texts = (node.innerText || '').split('\n');
            for (const el of node.querySelectorAll('[aria-label], [title], [data-tooltip-content]')) {
                if (!el.getClientRects().length) continue;
                texts.push(el.getAttribute('aria-label'), el.getAttribute('title'),
                           el.getAttribute('data-tooltip-content'));
            }
            const normalized = new Set(texts.filter(Boolean).map(line => line.trim().toLowerCase()));
            if (labels.some(label => normalized.has(label.toLowerCase()))) return true;
        }
        return false;
    }""", labels)
    return ("found" if matches else "uncertain"), reference


def check_youtube_upload_error(page, ready=None, timeout=15000):
    failure = page.locator("ytcp-uploads-dialog").get_by_text(re.compile(
        r"^(?:Обробку припинено|Сталася (?:неочікувана )?помилка|Обработка прервана"
        r"|Произошла (?:непредвиденная )?ошибка|Processing abandoned|Processing stopped"
        r"|An unexpected error occurred|Something went wrong)[.!]?$", re.I)).filter(visible=True)
    if ready is not None:
        ready.or_(failure).first.wait_for(timeout=timeout)
    if failure.count():
        raise UploadRejected("YouTube Studio остановила обработку. "
                             "Нарежьте ролик заново в MP4 и загрузите новый файл. "
                             "Если ошибка повторится, проверьте этот MP4 прямой загрузкой в Studio.")


def post_youtube(page, path, job, report, receipt=lambda _id: None, handoff=lambda: None):
    page.set_default_timeout(15000)
    report("Открываем YouTube Studio…")
    channel = youtube_channel(page, report)
    uploader = youtube_upload_input(page, report)
    report("Передаём видеофайл в YouTube Studio…")
    handoff()
    uploader.set_input_files(str(path))
    wait_youtube_authorization(page, report)
    report("Заполняем название и описание видео в YouTube Studio…")
    wizard = page.locator("ytcp-uploads-dialog")
    title = wizard.locator("#title-textarea #textbox").filter(visible=True)
    check_youtube_upload_error(page, title, timeout=90000)
    title.fill(job["title"])
    wizard.locator("#description-textarea #textbox").filter(visible=True).fill(job["description"])
    report("Устанавливаем аудиторию видео в YouTube Studio…")
    audience = "VIDEO_MADE_FOR_KIDS_MFK" if job["kids"] else "VIDEO_MADE_FOR_KIDS_NOT_MFK"
    select_youtube_radio(page.locator(f'tp-yt-paper-radio-button[name="{audience}"]'),
                         "Не удалось проверить настройку аудитории YouTube.")
    youtube_disclosures(wizard, job, report)
    return finish_youtube(page, channel, job, report, receipt)


YOUTUBE_STEP = r"""wizard => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
        && !el.closest('[aria-hidden="true"], [inert]');
    const selectors = '#step-title, [role="heading"], h1, h2, h3, [aria-selected="true"],'
        + '[aria-current="step"], ytcp-video-metadata-editor, ytcp-video-elements,'
        + 'ytcp-uploads-checks, ytcp-video-visibility, [contenteditable="true"],'
        + 'tp-yt-paper-radio-button[name], [role="checkbox"][id]';
    const nodes = [];
    const roots = [wizard];
    for (const root of roots) {
        nodes.push(...root.querySelectorAll(selectors));
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot && visible(el)) roots.push(el.shadowRoot);
        }
    }
    const steps = nodes.filter(visible).map(el =>
        [el.tagName, el.id, el.getAttribute('name'), el.getAttribute('aria-label'),
         el.matches('#step-title,[role="heading"],h1,h2,h3,[aria-selected="true"],[aria-current="step"]')
            ? el.textContent.trim() : '']);
    return JSON.stringify([wizard.getAttribute('data-step'), steps]);
}"""


def advance_youtube_wizard(page, wizard, report):
    done = wizard.locator("#done-button").filter(visible=True)
    next_step = wizard.locator("#next-button").filter(visible=True)
    for _ in range(6):
        wait_youtube_authorization(page, report)
        check_youtube_upload_error(page)
        if done.count():
            return done
        report("Ждём перехода к следующему шагу YouTube Studio…")
        previous = wizard.evaluate(YOUTUBE_STEP)
        next_step.click(timeout=60000)
        page.wait_for_function(
            f"""([wizard, previous]) => {{
                const done = wizard.querySelector('#done-button');
                return !!done?.getClientRects().length || ({YOUTUBE_STEP})(wizard) !== previous;
            }}""",
            arg=[wizard.element_handle(), previous], polling=350, timeout=90000,
        )
    done.wait_for()
    return done


def finish_youtube(page, channel, job, report, receipt):
    wizard = page.locator("ytcp-uploads-dialog")
    done = advance_youtube_wizard(page, wizard, report)
    report("Настраиваем доступ к ролику в YouTube Studio…")
    visibility = page.locator(f'tp-yt-paper-radio-button[name="{job["privacy"].upper()}"]').filter(visible=True)
    select_youtube_radio(visibility, "Не удалось подтвердить доступ в YouTube Studio.")
    report("Ожидаем завершения загрузки YouTube…")
    # The video link identifies this upload before Studio replaces the wizard.
    link = wizard.locator('a[href*="youtu.be/"], a[href*="youtube.com/watch?"], '
                          'a[href*="youtube.com/shorts/"]').first
    check_youtube_upload_error(page, link.filter(visible=True), timeout=240000)
    pending_id = youtube_video_link(wizard)
    if not pending_id:
        raise ValueError("YouTube Studio не показал идентификатор загруженного ролика.")
    if job.get("resume_draft") and job.get("remote_id") and job["remote_id"] != pending_id:
        raise ValueError("Не удалось сверить идентификатор черновика. Откройте его в Studio и проверьте вручную.")
    receipt(pending_id)
    wizard.get_by_text(YOUTUBE_UPLOAD_PENDING).filter(visible=True).first.wait_for(state="hidden", timeout=480000)
    labels = (("Publish", "Опубликовать", "Опублікувати") if job["privacy"] == "public"
              else ("Save", "Сохранить", "Зберегти"))
    action = page.get_by_role("button", name=names(labels)).and_(done.or_(done.locator("button"))).filter(visible=True)
    wait_youtube_authorization(page, report)
    check_youtube_upload_error(page, action)
    select_youtube_radio(visibility, "Доступ изменился перед отправкой. Проверьте настройки в Studio.")
    report("Нажимаем «Опубликовать» в YouTube Studio…" if job["privacy"] == "public" else
           "Сохраняем ролик в YouTube Studio…")
    action.click(timeout=480000)
    wait_youtube_authorization(page, report)
    check_youtube_upload_error(page)
    report("Ждём, пока Studio применит выбранный доступ…")
    dialog = page.locator("ytcp-video-share-dialog, ytcp-uploads-still-processing-dialog").filter(visible=True)
    page.locator("body").filter(has_not=dialog).locator(done).wait_for(state="hidden", timeout=95000)
    check_youtube_upload_error(page)
    if dialog.count():
        confirmation = youtube_video_link(dialog.first)
        if confirmation and confirmation != pending_id:
            raise ValueError("YouTube Studio вернул подтверждение для другого ролика.")
    report("Сверяем ролик и доступ со списком YouTube Studio…")
    return confirm_youtube_listing(page, channel, pending_id, job)


def check_publication(events, profile, job):
    result, reference, detail = "uncertain", "", ""
    platform = job["platform"]
    try:
        with sync_playwright() as playwright:
            context = launch_profile(playwright, profile, background=True)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                if platform == "youtube":
                    channel = youtube_channel(page)
                    result, reference, _ = find_youtube_job(page, channel, job)
                    if result == "missing" and reference and youtube_edit_has_visibility(
                            page, reference, job["privacy"], timeout=5000):
                        result = "found"
                else:
                    result, reference = find_tiktok_job(page, job)
            finally:
                close_profile(context)
    except ValueError as error:
        result, detail = "uncertain", str(error)
    except (BrowserError, OSError):
        result, detail = "uncertain", "Studio не ответила при сверке публикации."
    except Exception:
        logging.exception("Could not check browser publication")
        result, detail = "uncertain", "Не удалось сверить ролик со списком Studio."
    messages = {
        "found": "",
        "draft": "Найден черновик YouTube. Нажмите «Завершить черновик», чтобы сохранить его с выбранным доступом.",
        "uploading": "YouTube Studio показывает, что загрузка файла ещё не завершена.",
        "reviewing": TIKTOK_REVIEW_NOTE,
        "missing": "Ролик пока не найден в Studio. Перед ручным повтором убедитесь, что его нет на площадке.",
        "ambiguous": "Найдено несколько совпадений. Проверьте нужный ролик вручную в Studio.",
        "uncertain": "Studio пока не подтвердила ролик с выбранным доступом.",
    }
    events.put(("studio_review", job["id"], (result, reference, detail or messages[result])))


def resume_youtube_draft(page, job, report, receipt):
    page.set_default_timeout(15000)
    channel = youtube_channel(page, report)
    result, _, url = find_youtube_job(page, channel, job)
    if result != "draft":
        raise ValueError("Studio не показал однозначный черновик. Выполните проверку задания ещё раз.")
    if page.url != url:
        open_youtube_studio(page, url)
    row = page.locator("ytcp-video-row").filter(has=page.get_by_text(job["title"], exact=True))
    draft = youtube_draft_button(row)
    draft.first.wait_for(timeout=20000)
    if draft.count() != 1:
        raise ValueError("Нужный черновик изменился. Откройте Studio и проверьте его.")
    draft.click()
    title = page.locator("#title-textarea #textbox").filter(visible=True)
    title.filter(has_text=job["title"]).wait_for(timeout=20000)
    if title.inner_text().strip() != job["title"]:
        raise ValueError("Название открытого черновика отличается от названия задания.")
    youtube_disclosures(page.locator("ytcp-uploads-dialog"), job, report)
    return finish_youtube(page, channel, job, report, receipt)


def send(events, profile, job):
    identifier = job["id"]
    reference = ""
    is_tiktok = job["platform"] == "tiktok"
    platform = "TikTok" if is_tiktok else "YouTube"
    phase = "Запускаем браузер с сохранённым профилем…"
    handed_off = bool(job.get("resume_draft"))

    def handoff():
        nonlocal handed_off
        handed_off = True

    def report(text):
        nonlocal phase
        phase = text
        events.put(("message", identifier, text))

    def receipt(video_id):
        nonlocal reference
        reference = video_id
        events.put(("receipt", identifier, video_id))

    context = None
    held = False
    with ExitStack() as stack:
        try:
            if not job.get("resume_draft"):
                path = Path(job["path"])
                try:
                    stat = path.stat()
                except OSError as error:
                    raise ValueError("Готовый ролик недоступен на диске. Проверьте файл в проекте.") from error
                if (stat.st_size, stat.st_mtime_ns) != (job["size"], job["mtime"]):
                    raise ValueError("Файл изменился после добавления. Проверьте его и добавьте в очередь заново.")
            playwright = stack.enter_context(sync_playwright())
            context = launch_profile(playwright, profile)
            stack.callback(close_profile, context)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                if job.get("resume_draft"):
                    reference = resume_youtube_draft(page, job, report, receipt)
                else:
                    post = post_tiktok if is_tiktok else post_youtube
                    reference = post(page, path, job, report, receipt, handoff)
            except BrowserTimeout:
                if not is_tiktok:
                    check_youtube_upload_error(page)
                raise
        except TikTokReviewPending as pending:
            stack.close()
            events.put(("studio_review", identifier, ("reviewing", pending.args[0], TIKTOK_REVIEW_NOTE)))
            return
        except TikTokConfirmationPending as pending:
            stack.close()
            events.put(("studio_review", identifier, ("submitted", pending.args[0],
                                                      "Ролик отправлен. Кадр сверит его со списком TikTok автоматически.")))
            return
        except (LoginRequired, ProfileBusy) as error:
            kind, reason = ("finish" if handed_off or reference else "login_required"), str(error)
        except UploadRejected as error:
            kind, reason = "upload_rejected", str(error)
        except ValueError as error:
            kind, reason = ("finish" if handed_off else "not_sent"), str(error)
        except (BrowserError, OSError) as error:
            logging.warning("%s Studio did not finish on %s: %s", platform, phase, type(error).__name__)
            reason = ("Истекло время ожидания ответа Studio." if isinstance(error, BrowserTimeout) else
                      "Окно Studio закрылось." if "closed" in str(error).partition("\n")[0].lower() else
                      "Связь со Studio прервалась.")
            kind = "finish" if handed_off else "preflight_retry"
        except Exception as error:
            logging.error("Unexpected %s Studio error: %s", platform, type(error).__name__)
            kind, reason = "finish", "Не удалось завершить сценарий. Проверьте результат в Studio."
        else:
            stack.close()
            events.put(("finish", identifier, (reference, "")))
            return

        detail = f"Последний шаг: «{phase.removesuffix('…')}». {reason}"
        held = context is not None and bool(context.pages)
        if held:
            events.put(("studio_window_open", job["platform"], None))
            if kind == "preflight_retry":
                kind = "not_sent"
        payload = {"finish": (reference, detail), "login_required": (job["platform"], detail)}.get(kind, detail)
        events.put((kind, identifier, payload))
        if held:
            try:
                # Keep Playwright alive on this thread so the actual Studio window stays open.
                while context.pages:
                    context.pages[0].wait_for_event("close", timeout=0)
            except (BrowserError, OSError):
                pass
    if held:
        events.put(("studio_window_closed", job["platform"], None))
