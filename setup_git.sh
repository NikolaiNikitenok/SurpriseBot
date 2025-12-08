#!/bin/bash

# Скрипт для настройки Git и публикации проекта на GitHub

echo "🚀 Настройка Git репозитория для SurpriseBot"
echo "=========================================="
echo ""

# Проверка установки Git
if ! command -v git &> /dev/null; then
    echo "❌ Git не установлен!"
    echo "Установите Git командой: sudo apt install git"
    exit 1
fi

echo "✅ Git установлен"
echo ""

# Инициализация репозитория (если еще не инициализирован)
if [ ! -d .git ]; then
    echo "📦 Инициализация Git репозитория..."
    git init
    echo "✅ Репозиторий инициализирован"
else
    echo "ℹ️  Git репозиторий уже инициализирован"
fi

echo ""

# Проверка конфигурации Git
if [ -z "$(git config user.name)" ]; then
    echo "⚙️  Настройка Git (нужно указать ваше имя и email)"
    read -p "Введите ваше имя: " GIT_NAME
    read -p "Введите ваш email: " GIT_EMAIL
    git config user.name "$GIT_NAME"
    git config user.email "$GIT_EMAIL"
    echo "✅ Git настроен"
else
    echo "✅ Git уже настроен: $(git config user.name) <$(git config user.email)>"
fi

echo ""

# Добавление файлов
echo "📝 Добавление файлов в репозиторий..."
git add .gitignore
git add requirements.txt
git add README.md
git add main.py
git add SETUP_GITHUB.md
echo "✅ Файлы добавлены"

echo ""

# Проверка статуса
echo "📊 Статус репозитория:"
git status --short

echo ""

# Создание коммита
echo "💾 Создание коммита..."
git commit -m "Initial commit: Telegram bot for raffles with referral system

Features:
- Raffle creation and management
- Referral system with weighted random selection
- Admin panel with full control
- Export participants to CSV
- Mass notifications
- User statistics and analytics
- Ban/unban system
- Raffle templates
- Automatic subscription checking
- Transparent winner selection process"

echo "✅ Коммит создан"
echo ""

# Информация о следующих шагах
echo "═══════════════════════════════════════"
echo "📋 СЛЕДУЮЩИЕ ШАГИ:"
echo "═══════════════════════════════════════"
echo ""
echo "1. Создайте репозиторий на GitHub:"
echo "   Перейдите на: https://github.com/new"
echo "   Создайте новый репозиторий (например: SurpriseBot)"
echo ""
echo "2. После создания репозитория выполните:"
echo ""
echo "   git remote add origin https://github.com/YOUR_USERNAME/SurpriseBot.git"
echo "   git branch -M main"
echo "   git push -u origin main"
echo ""
echo "   (Замените YOUR_USERNAME на ваш GitHub username)"
echo ""
echo "═══════════════════════════════════════"

