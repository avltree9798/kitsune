# __APP_NAME__

A [Kitsune](https://github.com/avltree9798/kitsune) application.

```bash
pip install -r requirements.txt
python shokunin key:generate
python shokunin migrate --seed
python shokunin serve          # http://127.0.0.1:8000
python shokunin test
```

`python shokunin list` shows every command; `python shokunin make:controller PostController --resource --model=Post` scaffolds code.

## Front-end assets (Vite)

```bash
npm install
npm run dev      # a dev server with hot reload; the application finds it through public/hot
npm run build    # production assets in public/build, found through its manifest
```

Layouts load them with `{{ vite(['resources/css/app.css', 'resources/js/app.js']) }}`. `vite.kitsune.js` is the small Vite plugin that makes this work; it is yours to edit.
