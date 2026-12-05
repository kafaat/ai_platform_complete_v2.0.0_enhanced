# SAHOOL v8.0 — Frontend

> منصة الزراعة الذكية اليمنية — React + TypeScript + Vite

## 🚀 تشغيل سريع

```bash
npm install
npm run dev
# افتح: http://localhost:5173
```

## 📦 بناء للإنتاج

```bash
npm run build
# الملفات في: dist/
```

## 🗂 الصفحات

لا يُنسَخ عددُ الصفحات هنا (كان «9 صفحات» فانحرف). السجلّ القانونيّ هو `ALL_ROUTES` في
`src/lib/routes.ts` (المسار والعنوان والنضج لكلّ صفحة)، والمُصيِّر هو `switch(page)` في
`src/App.tsx`، والملفّات في `src/sections/`.

## ⚙️ متغيرات البيئة (.env)

المرجع الكامل `frontend/.env.example`. الافتراضيّ `VITE_API_MODE=gateway`: الواجهة تنادي
مسارات نسبيّة عبر البوّابة (و`vite dev` يحاكيها بوكيل `vite.config.ts`). `VITE_MOCK_MODE=true`
للتجريب فقط. لا مفتاح نموذج لغويّ في الواجهة.

## 🔗 يتصل بـ

- البوّابة (nginx/Kong) → خدمات المنصّة (`/api/...`، `/auth/...`).
- المستشار الذكي (`ChatbotPage.tsx`) → `POST /api/ai-agronomist/chat` عبر البوّابة، لا Claude API مباشرةً.
