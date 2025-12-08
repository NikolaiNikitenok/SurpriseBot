#!/bin/bash

# Быстрый старт для публикации в GitHub

set -e

echo "🚀 Публикация SurpriseBot в GitHub"
echo "=================================="
echo ""

# Проверка Git
if ! command -v git &> /dev/null; then
    echo "❌ Git не установлен!"
    echo ""
    echo "Установите Git командой:"
    echo "  sudo apt update && sudo apt install git -y"
    echo ""
    exit 1
fi

echo "✅ Git установлен: $(git --version)"
echo ""

# Настройка Git (если не настроен)
if [ -z "$(git config --global user.name 2>/dev/null)" ]; then
    echo "⚙️  Настройка Git..."
    read -p "Введите ваше имя для Git: " GIT_NAME
    read -p "Введите ваш email для Git: " GIT_EMAIL
    git config --global user.name "$GIT_NAME"
    git config --global user.email "$GIT_EMAIL"
    echo "✅ Git настроен"
else
    echo "✅ Git уже настроен: $(git config --global user.name) <$(git config --global user.email)>"
fi

echo ""

# Инициализация репозитория
if [ ! -d .git ]; then
    echo "📦 Инициализация Git репозитория..."
    git init
    echo "✅ Репозиторий инициализирован"
else
    echo "ℹ️  Репозиторий уже инициализирован"
fi

echo ""

# Добавление файлов
echo "📝 Добавление файлов..."
git add .gitignore requirements.txt README.md main.py SETUP_GITHUB.md PUBLISH.md QUICK_START.sh setup_git.sh 2>/dev/null || true
git add .gitignore requirements.txt README.md main.py SETUP_GITHUB.md PUBLISH.md QUICK_START.sh setup_git.sh

# Проверка что файлы добавлены
if git diff --staged --quiet; then
    echo "ℹ️  Нет новых файлов для добавления"
else
    echo "✅ Файлы добавлены"
fi

echo ""

# Создание коммита
if git diff --staged --quiet && [ -n "$(git log -1 2>/dev/null)" ]; then
    echo "ℹ️  Коммит уже существует"
else
    echo "💾 Создание коммита..."
    git commit -m "Initial commit: Telegram bot for raffles with referral system

Features:
- Raffle creation and management with customizable timeframes
- Referral system with weighted random winner selection
- Comprehensive admin panel
- CSV export of participants data
- Mass notifications (to participants or all users)
- Detailed user statistics and analytics
- Ban/unban user management
- Raffle templates for quick creation
- Automatic subscription checking
- Transparent winner selection process
- Participant list visibility
- Change history logging"
    echo "✅ Коммит создан"
fi

echo ""

# Информация о следующих шагах
echo "═══════════════════════════════════════════════════════"
echo "📋 СЛЕДУЮЩИЕ ШАГИ:"
echo "═══════════════════════════════════════════════════════"
echo ""
echo "1️⃣  Создайте репозиторий на GitHub:"
echo "   👉 https://github.com/new"
echo ""
echo "   • Название: SurpriseBot (или любое другое)"
echo "   • Выберите Public или Private"
echo "   • НЕ добавляйте README, .gitignore, лицензию"
echo "   • Нажмите 'Create repository'"
echo ""
echo "2️⃣  После создания репозитория выполните:"
echo ""
read -p "Введите ваш GitHub username: " GITHUB_USER
read -p "Введите название репозитория (по умолчанию SurpriseBot): " REPO_NAME
REPO_NAME=${REPO_NAME:-SurpriseBot}

echo ""
echo "Подключение к GitHub..."
git remote remove origin 2>/dev/null || true
git remote add origin "https://github.com/${GITHUB_USER}/${REPO_NAME}.git"
git branch -M main 2>/dev/null || true

echo ""
echo "✅ Репозиторий подключен!"
echo ""
echo "3️⃣  Отправка кода на GitHub..."
echo "   (Может потребоваться авторизация)"
echo ""

# Попытка отправки
if git push -u origin main 2>&1; then
    echo ""
    echo "🎉 УСПЕХ! Код опубликован на GitHub!"
    echo "   👉 https://github.com/${GITHUB_USER}/${REPO_NAME}"
else
    echo ""
    echo "⚠️  Не удалось отправить автоматически."
    echo ""
    echo "Выполните вручную:"
    echo "   git push -u origin main"
    echo ""
    echo "Если потребуется авторизация:"
    echo "   • Используйте Personal Access Token вместо пароля"
    echo "   • Или настройте SSH ключ"
fi

echo ""
echo "═══════════════════════════════════════════════════════"

