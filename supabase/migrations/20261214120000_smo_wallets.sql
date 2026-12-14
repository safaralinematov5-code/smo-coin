create table if not exists public.smo_wallets (
  telegram_id bigint primary key,
  app_id text not null unique check (app_id ~ '^[0-9]{8,10}$'),
  display_name text not null default '',
  username text,
  photo_url text,
  balance bigint not null default 0 check (balance >= 0),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.smo_daily_taps (
  telegram_id bigint not null references public.smo_wallets(telegram_id) on delete cascade,
  tap_day date not null,
  tap_count integer not null default 0 check (tap_count between 0 and 200),
  primary key (telegram_id, tap_day)
);

create table if not exists public.smo_coin_transfers (
  transfer_id uuid primary key,
  from_telegram_id bigint not null references public.smo_wallets(telegram_id),
  to_telegram_id bigint not null references public.smo_wallets(telegram_id),
  amount bigint not null check (amount >= 100),
  created_at timestamptz not null default now(),
  check (from_telegram_id <> to_telegram_id)
);

alter table public.smo_wallets enable row level security;
alter table public.smo_daily_taps enable row level security;
alter table public.smo_coin_transfers enable row level security;

revoke all on public.smo_wallets, public.smo_daily_taps, public.smo_coin_transfers
  from anon, authenticated;
grant select, insert, update on public.smo_wallets to service_role;
grant select, insert, update on public.smo_daily_taps to service_role;
grant select, insert on public.smo_coin_transfers to service_role;

create or replace function public.smo_transfer_coins(
  p_from_telegram_id bigint,
  p_to_app_id text,
  p_amount bigint,
  p_transfer_id uuid
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_to_telegram_id bigint;
  v_from_balance bigint;
  v_to_balance bigint;
  v_to_name text;
  v_to_username text;
  v_old_transfer public.smo_coin_transfers%rowtype;
begin
  if p_amount < 100 or p_amount > 999999999 then
    return jsonb_build_object('ok', false, 'error', 'Noto‘g‘ri miqdor');
  end if;

  select telegram_id into v_to_telegram_id
  from public.smo_wallets
  where app_id = p_to_app_id;

  if v_to_telegram_id is null then
    return jsonb_build_object('ok', false, 'error', 'Bu ID mavjud emas');
  end if;
  if v_to_telegram_id = p_from_telegram_id then
    return jsonb_build_object('ok', false, 'error', 'O‘zingizga yubora olmaysiz');
  end if;

  perform 1
  from public.smo_wallets
  where telegram_id in (p_from_telegram_id, v_to_telegram_id)
  order by telegram_id
  for update;

  select * into v_old_transfer
  from public.smo_coin_transfers
  where transfer_id = p_transfer_id;

  select balance into v_from_balance
  from public.smo_wallets
  where telegram_id = p_from_telegram_id;
  if not found then
    return jsonb_build_object('ok', false, 'error', 'Hamyon topilmadi');
  end if;

  select balance, display_name, username
    into v_to_balance, v_to_name, v_to_username
  from public.smo_wallets
  where telegram_id = v_to_telegram_id;

  if v_old_transfer.transfer_id is not null then
    if v_old_transfer.from_telegram_id <> p_from_telegram_id
       or v_old_transfer.to_telegram_id <> v_to_telegram_id
       or v_old_transfer.amount <> p_amount then
      return jsonb_build_object('ok', false, 'error', 'Transfer takrorlandi');
    end if;
    return jsonb_build_object(
      'ok', true, 'balance', v_from_balance,
      'name', v_to_name, 'username', v_to_username
    );
  end if;

  if v_from_balance < p_amount then
    return jsonb_build_object('ok', false, 'error', 'Balans yetarli emas');
  end if;

  insert into public.smo_coin_transfers
    (transfer_id, from_telegram_id, to_telegram_id, amount)
  values
    (p_transfer_id, p_from_telegram_id, v_to_telegram_id, p_amount);

  update public.smo_wallets
  set balance = balance - p_amount, updated_at = now()
  where telegram_id = p_from_telegram_id
  returning balance into v_from_balance;

  update public.smo_wallets
  set balance = balance + p_amount, updated_at = now()
  where telegram_id = v_to_telegram_id
  returning balance into v_to_balance;

  return jsonb_build_object(
    'ok', true, 'balance', v_from_balance,
    'name', v_to_name, 'username', v_to_username
  );
end;
$$;

create or replace function public.smo_record_taps(
  p_telegram_id bigint,
  p_count integer
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_day date := (now() at time zone 'Asia/Tashkent')::date;
  v_count integer;
  v_accepted integer;
  v_balance bigint;
begin
  if p_count < 1 or p_count > 200 then
    return jsonb_build_object('ok', false, 'error', 'Noto‘g‘ri bosishlar soni');
  end if;

  perform 1 from public.smo_wallets
  where telegram_id = p_telegram_id
  for update;
  if not found then
    return jsonb_build_object('ok', false, 'error', 'Hamyon topilmadi');
  end if;

  insert into public.smo_daily_taps (telegram_id, tap_day, tap_count)
  values (p_telegram_id, v_day, 0)
  on conflict (telegram_id, tap_day) do nothing;

  select tap_count into v_count
  from public.smo_daily_taps
  where telegram_id = p_telegram_id and tap_day = v_day
  for update;

  v_accepted := least(p_count, 200 - v_count);
  if v_accepted <= 0 then
    select balance into v_balance from public.smo_wallets
    where telegram_id = p_telegram_id;
    return jsonb_build_object(
      'ok', false, 'error', 'Bugungi limit tugadi',
      'balance', v_balance, 'energy', 0
    );
  end if;

  update public.smo_daily_taps
  set tap_count = tap_count + v_accepted
  where telegram_id = p_telegram_id and tap_day = v_day
  returning tap_count into v_count;

  update public.smo_wallets
  set balance = balance + v_accepted, updated_at = now()
  where telegram_id = p_telegram_id
  returning balance into v_balance;

  return jsonb_build_object(
    'ok', true, 'balance', v_balance,
    'energy', 200 - v_count, 'accepted', v_accepted
  );
end;
$$;

revoke all on function public.smo_transfer_coins(bigint, text, bigint, uuid)
  from public, anon, authenticated;
revoke all on function public.smo_record_taps(bigint, integer)
  from public, anon, authenticated;
grant execute on function public.smo_transfer_coins(bigint, text, bigint, uuid)
  to service_role;
grant execute on function public.smo_record_taps(bigint, integer)
  to service_role;
