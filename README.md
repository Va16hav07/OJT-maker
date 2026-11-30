# OJT Journal Maker

Fill your OJT (On-the-Job Training) daily journal PDF automatically. Upload your template, describe your internship work, and AI writes one entry per day straight onto the PDF pages.

Works with **Google Gemini**, **OpenRouter** or **Groq**.

---

## ⚙️ Setup

You need **Python 3.10 or newer**. Check with `python3 --version` (macOS/Linux) or `py --version` (Windows).

**1. Download the project**
```bash
git clone https://github.com/Va16hav07/OJT-maker.git
cd OJT-maker
```

**2. Install**

Linux / macOS:
```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
```

Windows:
```powershell
py -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
```

**3. Run**

Linux / macOS:
```bash
python -m uvicorn main:app --reload
```

Windows:
```powershell
venv\Scripts\python -m uvicorn main:app --reload
```

Open **http://localhost:8000** in your browser.

---

## 🔑 API Key

You need a key from **one** of these:

- **Google Gemini** (free): [aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey)
- **OpenRouter** (free models available): [openrouter.ai/keys](https://openrouter.ai/keys)
- **Groq** (free, no card needed): [console.groq.com/keys](https://console.groq.com/keys)

**Paste your key in the app, under "AI provider".** Don't put it in a `.env` file or environment variable, because the app doesn't read keys from there. Your key is only used for that request and is never saved.

**Rate limits?** You can paste several keys in the same field, separated by commas; the app moves to the next when one hits a limit. This only adds quota if the keys belong to different Google projects or Groq organizations. OpenRouter limits are global, so extra keys there don't help.

---

## 🚀 How to Use

1. **Upload** your journal PDF template. If you don't have one, use the **Default template PDF** link on the page.
2. **Fill in** your dates, the days to skip, OJT timing, department, designation and a description of your work.
3. **Choose an AI provider** and paste your API key. Leave the model field blank to use the default. For OpenRouter, the default is a free model. For Groq, the default is `openai/gpt-oss-120b` on the free tier.
4. Click **Split my work into days**, then check and edit each day.
5. Click **Generate PDF**, wait for it to finish, and **download** your journal.

---

## ❓ Troubleshooting

- **Install error about Python version:** install Python 3.10+, delete the `venv` folder and install again.
- **`uvicorn` not found:** use the `python -m uvicorn …` command shown above.
- **Port 8000 in use:** add `--port 8001` and open http://localhost:8001.
- **API key rejected:** make sure the key matches the provider you picked. Gemini keys start with `AIza`, OpenRouter keys start with `sk-or-` and Groq keys start with `gsk_`.
- **Per-minute limit:** wait a minute and try again. Finished days are kept, so only the rest is written.
- **Daily quota used up:** waiting a minute won't help. Switch model or provider, or try again after the quota resets.
- **Deploying:** use a long-running host (Render, Railway, a VPS). Jobs live in server memory and the bundled template is over Vercel's 4.5 MB request limit, so serverless hosting is unreliable.
- **Groq "request too big":** Groq's free tier limits tokens per minute. Shorten the work description, or try another Groq model in the model field.
- **OpenRouter out of credits:** add credits, or type a free model ending in `:free` in the model field.

---

## ☕ Support

If this project helps you, you can support it here:
[buymeachai.in/va16hav](https://buymeachai.in/va16hav)
