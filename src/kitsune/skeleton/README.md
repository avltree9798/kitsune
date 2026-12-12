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
