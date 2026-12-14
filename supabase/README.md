# SMO Coin hamyonini yoqish

Yangi `wallet-transfer` Edge Function mavjud `clever-handler`ga tegmaydi.
Telegram Mini App `initData` imzosini tekshiradi; jo‘natuvchi ID yoki balansni
brauzerdan qabul qilmaydi. Serverdagi hamyonlar 0 balansdan boshlanadi.
Avvalgi brauzer balanslari alohida qoladi va yuborish uchun ishlatilmaydi.
Serverga yoziladigan bosish mukofoti: har bosishga 1 tanga, Toshkent vaqti
bo‘yicha kuniga ko‘pi bilan 200 bosish.
Vazifa, promo, sandiq, referal va xarid mukofotlari hozircha bu server balansiga
ulanmagan va yuboriladigan balansni oshirmaydi.

1. Supabase CLI bilan loyihani ulang va migratsiyani qo‘llang:
   `supabase link --project-ref vzlogyxigjqygcycwknr`
   `supabase db push`
2. Supabase Edge Function Secrets bo‘limiga Telegram bot tokenini qo‘shing:
   `supabase secrets set TELEGRAM_BOT_TOKEN=<bot-token>`
   Admin ID’lari koddagidan farq qilsa, `ADMIN_TELEGRAM_ID` va `ADMIN_APP_ID`
   secretlarini ham belgilang. Hozirgi qiymat: `8969194995`.
3. Faqat hamyon funksiyasini deploy qiling:
   `supabase functions deploy wallet-transfer`

Supabase Edge Functions `SUPABASE_URL` va `SUPABASE_SERVICE_ROLE_KEY`ni beradi.
Service-role kaliti va bot tokenini `index.html`ga qo‘ymang yoki boshqalarga
yubormang. SQL migratsiyasidagi hamyon jadvallarida ommaviy RLS ruxsati yo‘q.
