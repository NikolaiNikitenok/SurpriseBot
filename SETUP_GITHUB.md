# Инструкция по публикации в GitHub

## Шаг 1: Установка Git

Если Git не установлен, выполните:
```bash
sudo apt update
sudo apt install git
```

## Шаг 2: Настройка Git (если еще не настроен)

```bash
git config --global user.name "Ваше Имя"
git config --global user.email "your.email@example.com"
```

## Шаг 3: Инициализация репозитория

```bash
cd /home/nikolai/Projects/SurpriseBot
git init
```

## Шаг 4: Добавление файлов

```bash
git add .gitignore
git add requirements.txt
git add README.md
git add main.py
```

## Шаг 5: Первый коммит

```bash
git commit -m "Initial commit: Telegram bot for raffles with referral system"
```

## Шаг 6: Создание репозитория на GitHub

1. Перейдите на https://github.com
2. Нажмите кнопку "+" в правом верхнем углу
3. Выберите "New repository"
4. Введите название репозитория (например: `SurpriseBot`)
5. Выберите Public или Private
6. НЕ добавляйте README, .gitignore или лицензию (они уже есть)
7. Нажмите "Create repository"

## Шаг 7: Подключение к GitHub и отправка

После создания репозитория GitHub покажет команды. Выполните:

```bash
git remote add origin https://github.com/ВАШ_USERNAME/SurpriseBot.git
git branch -M main
git push -u origin main
```

Замените `ВАШ_USERNAME` на ваш GitHub username.

## Альтернативный способ (через SSH)

Если у вас настроен SSH ключ:

```bash
git remote add origin git@github.com:ВАШ_USERNAME/SurpriseBot.git
git branch -M main
git push -u origin main
```

## Важно!

- Файл `.env` уже добавлен в `.gitignore` и не будет загружен в GitHub
- Создайте файл `.env.example` как шаблон (уже создан)
- Не публикуйте токены и пароли!

