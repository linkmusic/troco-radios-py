"""Idiomas da interface: todos os do AzuraCast oficial (20).

O frontend Vue (baseado no AzuraCast oficial) já traz as traduções
en_US/es_ES/pt_BR no bundle; este módulo só decide QUAL locale vai
nos globals da página (login, painel e páginas públicas).

Ordem de escolha:
1. preferência salva do usuário (painel, quando logado);
2. ``?lang=`` na URL (en, es, pt, en_US, es-ES...);
3. cookie ``troco_locale`` (gravado ao escolher no login);
4. ``Accept-Language`` do navegador;
5. ``TROCO_LOCALE`` no ambiente (idioma padrão da instância);
6. pt_BR.
"""

from __future__ import annotations

import os

# Todos os idiomas do AzuraCast oficial presentes no bundle Vue,
# mais o en_US (idioma-fonte das strings, sem arquivo de tradução).
SUPPORTED_LOCALES = {
    "pt_BR": "Português (Brasil)",
    "pt_PT": "Português (Portugal)",
    "en_US": "English",
    "es_ES": "Español",
    "de_DE": "Deutsch",
    "fr_FR": "Français",
    "it_IT": "Italiano",
    "nl_NL": "Nederlands",
    "pl_PL": "Polski",
    "cs_CZ": "Čeština",
    "el_GR": "Ελληνικά",
    "hu_HU": "Magyar",
    "nb_NO": "Norsk bokmål",
    "sv_SE": "Svenska",
    "tr_TR": "Türkçe",
    "ru_RU": "Русский",
    "uk_UA": "Українська",
    "ja_JP": "日本語",
    "ko_KR": "한국어",
    "zh_CN": "中文（简体）",
}

_LOCALE_PARTS = {
    code: (code.split("_")[0], code.replace("_", "-"))
    for code in SUPPORTED_LOCALES
}

# Atalhos: "en" -> en_US, "pt" -> pt_BR, "de" -> de_DE etc.
_ALIASES = {}
for _code in SUPPORTED_LOCALES:
    _ALIASES[_code.lower().replace("_", "-")] = _code
    _ALIASES.setdefault(_code.split("_")[0], _code)
_ALIASES["pt"] = "pt_BR"
_ALIASES["en"] = "en_US"
_ALIASES["es"] = "es_ES"
_ALIASES["no"] = "nb_NO"
_ALIASES["zh"] = "zh_CN"

COOKIE_NAME = "troco_locale"

# Textos do servidor fora do Vue (login, títulos, erros do login).
# PT/EN/ES traduzidos; os demais idiomas usam o inglês aqui
# (a interface Vue em si vem traduzida do bundle oficial).
MESSAGES = {
    "pt_BR": {
        "panel_description": "Painel da rádio",
        "setup_title": "Instalação do Troço Rádios",
        "setup_welcome": "Bem-vindo! Crie sua conta de administrador e sua primeira rádio.",
        "setup_admin_account": "Conta de administrador",
        "setup_your_name": "Seu nome",
        "setup_email": "Endereço de e-mail",
        "setup_password": "Senha",
        "setup_password_hint": "Mínimo de 8 caracteres.",
        "setup_station": "Sua primeira rádio",
        "setup_station_name": "Nome da rádio",
        "setup_station_description": "Descrição (opcional)",
        "setup_timezone": "Fuso horário",
        "setup_button": "CRIAR CONTA E RÁDIO",
        "setup_done": "Pronto! Entre com seu e-mail e senha.",
        "login_invalid": "E-mail ou senha inválidos.",
        "login_blocked": ("Muitas tentativas de login. "
                          "Aguarde alguns minutos e tente de novo."),
        "login_2fa_required": ("Esta conta usa autenticação em dois "
                               "fatores. Entre com e-mail, senha e o "
                               "código do aplicativo autenticador."),
        "login_link_invalid": "Link de login inválido ou expirado.",
        "close": "Fechar",
        "history": "Histórico",
        "ondemand": "Sob demanda",
        "schedule": "Programação",
        "requests": "Pedidos",
    },
    "en_US": {
        "panel_description": "Radio panel",
        "setup_title": "Troço Rádios Setup",
        "setup_welcome": "Welcome! Create your administrator account and your first station.",
        "setup_admin_account": "Administrator account",
        "setup_your_name": "Your name",
        "setup_email": "Email address",
        "setup_password": "Password",
        "setup_password_hint": "At least 8 characters.",
        "setup_station": "Your first station",
        "setup_station_name": "Station name",
        "setup_station_description": "Description (optional)",
        "setup_timezone": "Timezone",
        "setup_button": "CREATE ACCOUNT AND STATION",
        "setup_done": "Done! Sign in with your email and password.",
        "login_invalid": "Invalid email or password.",
        "login_blocked": ("Too many login attempts. "
                          "Wait a few minutes and try again."),
        "login_2fa_required": ("This account uses two-factor "
                               "authentication. Sign in with your email, "
                               "password and the code from your "
                               "authenticator app."),
        "login_link_invalid": "Invalid or expired login link.",
        "close": "Close",
        "history": "History",
        "ondemand": "On demand",
        "schedule": "Schedule",
        "requests": "Requests",
    },
    "es_ES": {
        "panel_description": "Panel de la radio",
        "setup_title": "Instalación de Troço Rádios",
        "setup_welcome": "¡Bienvenido! Crea tu cuenta de administrador y tu primera radio.",
        "setup_admin_account": "Cuenta de administrador",
        "setup_your_name": "Tu nombre",
        "setup_email": "Dirección de correo",
        "setup_password": "Contraseña",
        "setup_password_hint": "Mínimo de 8 caracteres.",
        "setup_station": "Tu primera radio",
        "setup_station_name": "Nombre de la radio",
        "setup_station_description": "Descripción (opcional)",
        "setup_timezone": "Zona horaria",
        "setup_button": "CREAR CUENTA Y RADIO",
        "setup_done": "¡Listo! Entra con tu correo y contraseña.",
        "login_invalid": "Correo o contraseña no válidos.",
        "login_blocked": ("Demasiados intentos de inicio de sesión. "
                          "Espera unos minutos e inténtalo de nuevo."),
        "login_2fa_required": ("Esta cuenta usa autenticación en dos "
                               "factores. Inicia sesión con tu correo, "
                               "contraseña y el código de la aplicación "
                               "de autenticación."),
        "login_link_invalid": "Enlace de inicio de sesión no válido o caducado.",
        "close": "Cerrar",
        "history": "Historial",
        "ondemand": "A la carta",
        "schedule": "Programación",
        "requests": "Peticiones",
    },
    "cs_CZ": {'setup_admin_account': 'Účet správce',
 'setup_button': 'VYTVOŘIT ÚČET A STANICI',
 'setup_done': 'Hotovo! Přihlaste se svým e-mailem a heslem.',
 'setup_email': 'E-mailová adresa',
 'setup_password': 'Heslo',
 'setup_password_hint': 'Nejméně 8 znaků.',
 'setup_station': 'Vaše první stanice',
 'setup_station_description': 'Popis (nepovinné)',
 'setup_station_name': 'Název stanice',
 'setup_timezone': 'Časové pásmo',
 'setup_title': 'Instalace Troço Rádios',
 'setup_welcome': 'Vítejte! Vytvořte si účet správce a svou první stanici.',
 'setup_your_name': 'Vaše jméno'},
    "de_DE": {'setup_admin_account': 'Administratorkonto',
 'setup_button': 'KONTO UND STATION ERSTELLEN',
 'setup_done': 'Fertig! Melde dich mit deiner E-Mail und deinem Passwort an.',
 'setup_email': 'E-Mail-Adresse',
 'setup_password': 'Passwort',
 'setup_password_hint': 'Mindestens 8 Zeichen.',
 'setup_station': 'Deine erste Station',
 'setup_station_description': 'Beschreibung (optional)',
 'setup_station_name': 'Name der Station',
 'setup_timezone': 'Zeitzone',
 'setup_title': 'Troço Rádios Installation',
 'setup_welcome': 'Willkommen! Erstelle dein Administratorkonto und deine erste Station.',
 'setup_your_name': 'Dein Name'},
    "el_GR": {'setup_admin_account': 'Λογαριασμός διαχειριστή',
 'setup_button': 'ΔΗΜΙΟΥΡΓΙΑ ΛΟΓΑΡΙΑΣΜΟΥ ΚΑΙ ΣΤΑΘΜΟΥ',
 'setup_done': 'Έτοιμο! Συνδεθείτε με το e-mail και τον κωδικό πρόσβασής σας.',
 'setup_email': 'Διεύθυνση e-mail',
 'setup_password': 'Κωδικός πρόσβασης',
 'setup_password_hint': 'Τουλάχιστον 8 χαρακτήρες.',
 'setup_station': 'Ο πρώτος σας σταθμός',
 'setup_station_description': 'Περιγραφή (προαιρετικό)',
 'setup_station_name': 'Όνομα σταθμού',
 'setup_timezone': 'Ζώνη ώρας',
 'setup_title': 'Εγκατάσταση Troço Rádios',
 'setup_welcome': 'Καλώς ήρθατε! Δημιουργήστε τον λογαριασμό διαχειριστή και τον πρώτο σας σταθμό.',
 'setup_your_name': 'Το όνομά σας'},
    "fr_FR": {'setup_admin_account': 'Compte administrateur',
 'setup_button': 'CRÉER LE COMPTE ET LA STATION',
 'setup_done': 'Terminé ! Connectez-vous avec votre e-mail et votre mot de passe.',
 'setup_email': 'Adresse e-mail',
 'setup_password': 'Mot de passe',
 'setup_password_hint': 'Au moins 8 caractères.',
 'setup_station': 'Votre première station',
 'setup_station_description': 'Description (optionnel)',
 'setup_station_name': 'Nom de la station',
 'setup_timezone': 'Fuseau horaire',
 'setup_title': 'Installation de Troço Rádios',
 'setup_welcome': 'Bienvenue ! Créez votre compte administrateur et votre première station.',
 'setup_your_name': 'Votre nom'},
    "hu_HU": {'setup_admin_account': 'Rendszergazdai fiók',
 'setup_button': 'FIÓK ÉS ÁLLOMÁS LÉTREHOZÁSA',
 'setup_done': 'Kész! Jelentkezz be az e-mail címeddel és jelszavaddal.',
 'setup_email': 'E-mail cím',
 'setup_password': 'Jelszó',
 'setup_password_hint': 'Legalább 8 karakter.',
 'setup_station': 'Az első állomásod',
 'setup_station_description': 'Leírás (nem kötelező)',
 'setup_station_name': 'Állomás neve',
 'setup_timezone': 'Időzóna',
 'setup_title': 'Troço Rádios telepítés',
 'setup_welcome': 'Üdvözöljük! Hozza létre rendszergazdai fiókját és első állomását.',
 'setup_your_name': 'A neved'},
    "it_IT": {'setup_admin_account': 'Account amministratore',
 'setup_button': 'CREA ACCOUNT E STAZIONE',
 'setup_done': 'Fatto! Accedi con la tua e-mail e la tua password.',
 'setup_email': 'Indirizzo e-mail',
 'setup_password': 'Password',
 'setup_password_hint': 'Almeno 8 caratteri.',
 'setup_station': 'La tua prima stazione',
 'setup_station_description': 'Descrizione (facoltativo)',
 'setup_station_name': 'Nome della stazione',
 'setup_timezone': 'Fuso orario',
 'setup_title': 'Installazione di Troço Rádios',
 'setup_welcome': 'Benvenuto! Crea il tuo account amministratore e la tua prima stazione.',
 'setup_your_name': 'Il tuo nome'},
    "ja_JP": {'setup_admin_account': '管理者アカウント',
 'setup_button': 'アカウントとラジオ局を作成',
 'setup_done': '完了！メールアドレスとパスワードでログインしてください。',
 'setup_email': 'メールアドレス',
 'setup_password': 'パスワード',
 'setup_password_hint': '8文字以上。',
 'setup_station': '最初のラジオ局',
 'setup_station_description': '説明（任意）',
 'setup_station_name': 'ラジオ局名',
 'setup_timezone': 'タイムゾーン',
 'setup_title': 'Troço Rádios のセットアップ',
 'setup_welcome': 'ようこそ！管理者アカウントと最初のラジオ局を作成してください。',
 'setup_your_name': 'お名前'},
    "ko_KR": {'setup_admin_account': '관리자 계정',
 'setup_button': '계정 및 라디오 방송국 만들기',
 'setup_done': '완료! 이메일 주소와 비밀번호로 로그인하세요.',
 'setup_email': '이메일 주소',
 'setup_password': '비밀번호',
 'setup_password_hint': '최소 8자.',
 'setup_station': '첫 번째 라디오 방송국',
 'setup_station_description': '설명 (선택 사항)',
 'setup_station_name': '라디오 방송국 이름',
 'setup_timezone': '시간대',
 'setup_title': 'Troço Rádios 설치',
 'setup_welcome': '환영합니다! 관리자 계정과 첫 번째 라디오 방송국을 만드세요.',
 'setup_your_name': '이름'},
    "nb_NO": {'setup_admin_account': 'Administratorkonto',
 'setup_button': 'OPPRETT KONTO OG RADIOSTASJON',
 'setup_done': 'Ferdig! Logg inn med e-postadressen og passordet ditt.',
 'setup_email': 'E-postadresse',
 'setup_password': 'Passord',
 'setup_password_hint': 'Minst 8 tegn.',
 'setup_station': 'Din første radiostasjon',
 'setup_station_description': 'Beskrivelse (valgfritt)',
 'setup_station_name': 'Navn på radiostasjonen',
 'setup_timezone': 'Tidssone',
 'setup_title': 'Installasjon av Troço Rádios',
 'setup_welcome': 'Velkommen! Opprett administratorkontoen din og din første radiostasjon.',
 'setup_your_name': 'Navnet ditt'},
    "nl_NL": {'setup_admin_account': 'Beheerdersaccount',
 'setup_button': 'ACCOUNT EN STATION AANMAKEN',
 'setup_done': 'Klaar! Log in met je e-mailadres en wachtwoord.',
 'setup_email': 'E-mailadres',
 'setup_password': 'Wachtwoord',
 'setup_password_hint': 'Minimaal 8 tekens.',
 'setup_station': 'Je eerste station',
 'setup_station_description': 'Beschrijving (optioneel)',
 'setup_station_name': 'Naam van het station',
 'setup_timezone': 'Tijdzone',
 'setup_title': 'Troço Rádios installatie',
 'setup_welcome': 'Welkom! Maak je beheerdersaccount en je eerste station aan.',
 'setup_your_name': 'Je naam'},
    "pl_PL": {'setup_admin_account': 'Konto administratora',
 'setup_button': 'UTWÓRZ KONTO I STACJĘ',
 'setup_done': 'Gotowe! Zaloguj się swoim adresem e-mail i hasłem.',
 'setup_email': 'Adres e-mail',
 'setup_password': 'Hasło',
 'setup_password_hint': 'Minimum 8 znaków.',
 'setup_station': 'Twoja pierwsza stacja',
 'setup_station_description': 'Opis (opcjonalnie)',
 'setup_station_name': 'Nazwa stacji',
 'setup_timezone': 'Strefa czasowa',
 'setup_title': 'Instalacja Troço Rádios',
 'setup_welcome': 'Witamy! Utwórz konto administratora i swoją pierwszą stację.',
 'setup_your_name': 'Twoje imię'},
    "ru_RU": {'setup_admin_account': 'Учётная запись администратора',
 'setup_button': 'СОЗДАТЬ УЧЁТНУЮ ЗАПИСЬ И РАДИОСТАНЦИЮ',
 'setup_done': 'Готово! Войдите с вашим адресом электронной почты и паролем.',
 'setup_email': 'Адрес электронной почты',
 'setup_password': 'Пароль',
 'setup_password_hint': 'Не менее 8 символов.',
 'setup_station': 'Ваша первая радиостанция',
 'setup_station_description': 'Описание (необязательно)',
 'setup_station_name': 'Название радиостанции',
 'setup_timezone': 'Часовой пояс',
 'setup_title': 'Установка Troço Rádios',
 'setup_welcome': 'Добро пожаловать! Создайте учётную запись администратора и свою первую '
                  'радиостанцию.',
 'setup_your_name': 'Ваше имя'},
    "sv_SE": {'setup_admin_account': 'Administratörskonto',
 'setup_button': 'SKAPA KONTO OCH RADIOSTATION',
 'setup_done': 'Klart! Logga in med din e-postadress och ditt lösenord.',
 'setup_email': 'E-postadress',
 'setup_password': 'Lösenord',
 'setup_password_hint': 'Minst 8 tecken.',
 'setup_station': 'Din första radiostation',
 'setup_station_description': 'Beskrivning (valfritt)',
 'setup_station_name': 'Radiostationens namn',
 'setup_timezone': 'Tidszon',
 'setup_title': 'Installation av Troço Rádios',
 'setup_welcome': 'Välkommen! Skapa ditt administratörskonto och din första radiostation.',
 'setup_your_name': 'Ditt namn'},
    "tr_TR": {'setup_admin_account': 'Yönetici hesabı',
 'setup_button': 'HESAP VE RADYO OLUŞTUR',
 'setup_done': 'Hazır! E-posta adresiniz ve parolanızla giriş yapın.',
 'setup_email': 'E-posta adresi',
 'setup_password': 'Parola',
 'setup_password_hint': 'En az 8 karakter.',
 'setup_station': 'İlk radyonuz',
 'setup_station_description': 'Açıklama (isteğe bağlı)',
 'setup_station_name': 'Radyo adı',
 'setup_timezone': 'Saat dilimi',
 'setup_title': 'Troço Rádios Kurulumu',
 'setup_welcome': 'Hoş geldiniz! Yönetici hesabınızı ve ilk radyonuzu oluşturun.',
 'setup_your_name': 'Adınız'},
    "uk_UA": {'setup_admin_account': 'Обліковий запис адміністратора',
 'setup_button': 'СТВОРИТИ ОБЛІКОВИЙ ЗАПИС І РАДІОСТАНЦІЮ',
 'setup_done': 'Готово! Увійдіть за допомогою адреси електронної пошти та пароля.',
 'setup_email': 'Адреса електронної пошти',
 'setup_password': 'Пароль',
 'setup_password_hint': 'Щонайменше 8 символів.',
 'setup_station': 'Ваша перша радіостанція',
 'setup_station_description': "Опис (необов'язково)",
 'setup_station_name': 'Назва радіостанції',
 'setup_timezone': 'Часовий пояс',
 'setup_title': 'Встановлення Troço Rádios',
 'setup_welcome': 'Ласкаво просимо! Створіть обліковий запис адміністратора та свою першу '
                  'радіостанцію.',
 'setup_your_name': "Ваше ім'я"},
    "zh_CN": {'setup_admin_account': '管理员账户',
 'setup_button': '创建账户和电台',
 'setup_done': '完成！使用您的电子邮箱和密码登录。',
 'setup_email': '电子邮箱地址',
 'setup_password': '密码',
 'setup_password_hint': '至少 8 个字符。',
 'setup_station': '您的第一个电台',
 'setup_station_description': '描述（可选）',
 'setup_station_name': '电台名称',
 'setup_timezone': '时区',
 'setup_title': 'Troço Rádios 安装',
 'setup_welcome': '欢迎！创建您的管理员账户和第一个电台。',
 'setup_your_name': '您的姓名'},
}


def normalize_locale(value) -> str | None:
    if not value:
        return None
    key = str(value).strip().lower().replace("_", "-")
    if key in _ALIASES:
        return _ALIASES[key]
    short = key.split("-", 1)[0]
    return _ALIASES.get(short)


def default_locale() -> str:
    return (normalize_locale(os.environ.get("TROCO_LOCALE"))
            or normalize_locale(os.environ.get("AZURACAST_LOCALE"))
            or "pt_BR")


def locale_from_accept_language(header: str | None) -> str | None:
    if not header:
        return None
    candidates = []
    for part in header.split(","):
        bits = part.strip().split(";")
        tag = bits[0].strip()
        quality = 1.0
        for param in bits[1:]:
            param = param.strip()
            if param.startswith("q="):
                try:
                    quality = float(param[2:])
                except ValueError:
                    quality = 0.0
        locale = normalize_locale(tag)
        if locale and quality > 0:
            candidates.append((quality, locale))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def resolve_locale(request=None, user_locale=None) -> str:
    """Locale efetivo da página (ver ordem no topo do módulo)."""
    locale = normalize_locale(user_locale)
    if locale:
        return locale
    if request is not None:
        try:
            locale = normalize_locale(request.query_params.get("lang"))
        except Exception:
            locale = None
        if locale:
            return locale
        locale = normalize_locale(request.cookies.get(COOKIE_NAME))
        if locale:
            return locale
        locale = locale_from_accept_language(
            request.headers.get("accept-language"))
        if locale:
            return locale
    return default_locale()


def locale_globals(locale: str) -> dict:
    locale = normalize_locale(locale) or default_locale()
    short, dashes = _LOCALE_PARTS[locale]
    return {"locale": locale, "localeShort": short,
            "localeWithDashes": dashes}


def html_lang(locale: str) -> str:
    return _LOCALE_PARTS[normalize_locale(locale) or default_locale()][1]


def translate(locale: str, key: str) -> str:
    locale = normalize_locale(locale) or default_locale()
    if locale.startswith("pt"):
        locale = "pt_BR"
    return (MESSAGES.get(locale, {}).get(key)
            or MESSAGES["en_US"][key])
