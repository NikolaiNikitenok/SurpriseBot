# 📦 Публикация проекта в GitHub

## Быстрый старт

### Шаг 1: Установите Git

Если Git еще не установлен:
```bash
sudo apt update
sudo apt install git -y
```

### Шаг 2: Настройте Git (один раз)

```bash
git config --global user.name "Ваше Имя"
git config --global user.email "your.email@example.com"
```

### Шаг 3: Запустите скрипт настройки

```bash
cd /home/nikolai/Projects/SurpriseBot
./setup_git.sh
```

Или выполните команды вручную:

```bash
# Инициализация репозитория
git init

# Добавление файлов
git add .gitignore requirements.txt README.md main.py SETUP_GITHUB.md PUBLISH.md

# Создание коммита
git commit -m "Initial commit: Telegram bot for raffles with referral system"
```

### Шаг 4: Создайте репозиторий на GitHub

1. Перейдите на https://github.com/new
2. Название репозитория: `SurpriseBot` (или любое другое)
3. Выберите **Public** или **Private**
4. **НЕ** добавляйте README, .gitignore или лицензию (они уже есть)
5. Нажмите **"Create repository"**

### Шаг 5: Подключите GitHub и отправьте код

После создания репозитория GitHub покажет инструкции. Выполните:

```bash
# Замените YOUR_USERNAME на ваш GitHub username
git remote add origin https://github.com/YOUR_USERNAME/SurpriseBot.git
git branch -M main
git push -u origin main
```

Если потребуется авторизация:
- Используйте Personal Access Token вместо пароля
- Или настройте SSH ключ для GitHub

### Шаг 6: Проверка

Перейдите на `https://github.com/YOUR_USERNAME/SurpriseBot` - там должен быть ваш код!

---

## 🔐 Безопасность

✅ Файл `.env` уже в `.gitignore` - он не будет загружен
✅ Виртуальное окружение `venv/` тоже игнорируется
✅ Все приватные данные защищены

---

## 📝 Дальнейшие обновления

После изменений в коде:

```bash
git add .
git commit -m "Описание изменений"
git push
```

---

## ❓ Проблемы?

Если возникли проблемы:
1. Проверьте, что Git установлен: `git --version`
2. Проверьте настройки: `git config --list`
3. Убедитесь, что репозиторий создан на GitHub

