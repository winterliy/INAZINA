import discord
import asyncio
import time
import traceback
from discord import app_commands
from database import DatabaseManager
from managers.user_manager import UserManager
from managers.market_manager import MarketManager
from managers.bank_manager import BankManager
from managers.admin_manager import AdminManager
from managers.interest_manager import InterestManager
from managers.order_book_manager import OrderBookManager
from managers.option_manager import OptionManager
from managers.rate_manager import RateManager
from managers.investment_manager import InvestmentManager
from managers.futures_manager import FuturesManager
from managers.currency_exchange_manager import CurrencyExchangeManager
from managers.admin_control_manager import AdminControlManager
from managers.corporate_actions_manager import CorporateActionsManager
from managers.els_manager import ELSManager
from managers.capital_markets_manager import CapitalMarketsManager
from managers.market_session_manager import MarketSessionManager
from functions.admin_prefix import AdminPrefixRegistry
from functions.admin_access import BOOTSTRAP_ADMIN_IDS
from functions.interaction_reliability import (
    send_interaction_notice,
)
from functions.registration import RegistrationRequired


class InazinaBot(discord.Client):
    MARKET_UPDATE_INTERVAL_SECONDS = 1
    LOAN_PAYMENT_POLL_INTERVAL_SECONDS = 5
    BACKGROUND_ERROR_LOG_INTERVAL_SECONDS = 60
    BACKUP_INTERVAL_SECONDS = 86400
    _last_backup = 0.0

    def __init__(self, token):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(intents=intents, activity=discord.Game(name="숏치기"))
        
        self.token = token
        self.db = DatabaseManager()
        self.user_mgr = UserManager(self.db)
        self.order_book = OrderBookManager(self.db, self.user_mgr)
        self.option_mgr = OptionManager(self.db, self.user_mgr)
        self.order_book.option_manager = self.option_mgr
        self.rate_mgr = RateManager(self.db)
        self.investment_mgr = InvestmentManager(self.db, self.user_mgr)
        self.futures_mgr = FuturesManager(self.db, self.user_mgr)
        self.currency_mgr = CurrencyExchangeManager(self.db)
        from managers.lottery_manager import LotteryManager
        self.lottery_mgr = LotteryManager(self.db)
        self.order_book.futures_manager = self.futures_mgr
        self.market_mgr = MarketManager(self.db)
        self.bank_mgr = BankManager(self.db)
        self.admin_mgr = AdminManager(self.db)
        self.interest_mgr = InterestManager(self.db)
        self.treasury_bond_mgr = self.user_mgr.bond_manager
        self.tree = app_commands.CommandTree(self)
        self.command_registry = None
        self.admin_control = AdminControlManager(self)
        self.corporate_actions = CorporateActionsManager(self)
        self.els_mgr = ELSManager(self.db,self.user_mgr)
        self.capital_markets = CapitalMarketsManager(self.db,self.user_mgr,self.order_book)
        self.market_session = MarketSessionManager(self.db)
        from managers.depositary_receipt_manager import DepositaryReceiptManager
        self.dr_custody_mgr = DepositaryReceiptManager(self.db)
        self.prefix_registry = AdminPrefixRegistry(self)
        self._guild_commands_cleaned = False
        self._background_loops_started = False
        self._last_market_error_log = 0.0
        self._last_loan_error_log = 0.0
        self._last_option_error_log = 0.0
        self._last_product_error_log = 0.0
        self._resources_closed = False
        # SQLite has one writer.  The market tick and scheduled settlement loop
        # must therefore never enter their write phases at the same time.
        self._background_write_lock = asyncio.Lock()

    async def _warn_admins(self, title, description):
        """DM every administrator (role=admin and bootstrap IDs) an automatic warning."""
        rows = await asyncio.to_thread(self.db.users.execute, "SELECT user_id FROM users WHERE LOWER(role)='admin'")
        targets = {str(row["user_id"]) for row in rows} | set(BOOTSTRAP_ADMIN_IDS)
        embed = discord.Embed(title=f"⚠️ {title}", description=description, color=discord.Color.red())
        for target in targets:
            if not target.isdecimal():
                continue
            try:
                user = self.get_user(int(target)) or await self.fetch_user(int(target))
                await user.send(embed=embed)
            except discord.HTTPException:
                pass

    async def _run_background_write(self, callback, *args):
        """Run one blocking background mutation without overlapping another one."""
        async with self._background_write_lock:
            return await asyncio.to_thread(callback, *args)

    def _record_notification(self, user_id, kind, title, body, action_path):
        from managers.notification_manager import NotificationManager
        with self.db.atomic() as conn:
            NotificationManager.add(conn, user_id, kind, title, body, action_path=action_path, discord_sent=True)

    async def _notify(self, user_id, embed, kind, recipient=None, action_path=None):
        """One event, two places: the bell inbox on the web and the same message as a Discord DM.

        The bell is recorded first, so a person Discord cannot reach (left, blocked, DMs closed) still has it."""
        body = "\n".join(part for part in [embed.description or "",
                                          *(f"{field.name}: {field.value}" for field in embed.fields)] if part)
        try:
            await self._run_background_write(self._record_notification, str(user_id), kind, embed.title or "",
                                             body, action_path)
        except Exception as exc:
            print(f"[Notification Record Error] {user_id}: {exc}")
        try:
            recipient = recipient or self.get_user(int(user_id)) or await self.fetch_user(int(user_id))
            await recipient.send(embed=embed)
        except (discord.HTTPException, ValueError):
            pass          # not a reachable Discord user; the bell has it

    def _process_notification_work(self, now=None):
        """Return unchosen payouts to their payers and raise reminders that are due."""
        from managers.notification_manager import NotificationManager
        from managers.payout_manager import PayoutManager
        with self.db.atomic() as conn:
            returned = PayoutManager.expire_due(conn, now)
            reminders = NotificationManager.scan_due(conn, now)
        return len(returned), reminders

    def _pending_discord_notifications(self):
        from managers.notification_manager import NotificationManager
        with self.db.atomic() as conn:
            return NotificationManager.pending_discord(conn)

    def _mark_notifications_sent(self, ids):
        from managers.notification_manager import NotificationManager
        with self.db.atomic() as conn:
            NotificationManager.mark_discord_sent(conn, ids)

    async def notification_delivery_loop(self):
        """Send the Discord copy of notifications created inside the managers (payout choices, reminders...)."""
        while not self.is_closed():
            try:
                pending = await self._run_background_write(self._pending_discord_notifications)
                sent = []
                for item in pending:
                    try:
                        user_id = int(item["user_id"])
                        recipient = self.get_user(user_id) or await self.fetch_user(user_id)
                        text = item["body"] + (f"\n웹에서 확인: {item['action_path']}" if item["action_path"] else "")
                        await recipient.send(embed=discord.Embed(title=f"🔔 {item['title']}", description=text,
                                                                 color=discord.Color.blurple()))
                    except (discord.HTTPException, ValueError, TypeError):
                        pass          # not reachable on Discord; the bell still has it
                    sent.append(item["notification_id"])
                if sent:
                    await self._run_background_write(self._mark_notifications_sent, sent)
            except Exception as exc:
                print(f"[Notification Delivery Error] {type(exc).__name__}: {exc}")
            await asyncio.sleep(15)

    async def consent_delivery_loop(self):
        """Send the consent DMs for revisions the console marked unfavourable (functions/consent_views.py)."""
        from functions.consent_views import deliver_consent_requests
        while not self.is_closed():
            try:
                await deliver_consent_requests(self)
            except Exception as exc:
                print(f"[Consent Delivery Error] {type(exc).__name__}: {exc}")
            await asyncio.sleep(20)

    async def liquidity_loop(self):
        """Algorithmic liquidity companies requote the order book under their own names."""
        from managers.liquidity_manager import LiquidityManager
        manager = LiquidityManager(self.db, self.order_book)
        while not self.is_closed():
            try:
                await self._run_background_write(manager.run_cycle)
            except Exception as exc:
                print(f"[Liquidity Error] {type(exc).__name__}: {exc}")
            await asyncio.sleep(5)

    async def fx_reversal_loop(self):
        """Book the automatic reversing entries of FX revaluations once their period has ended."""
        from managers.fx_revaluation import FxRevaluation

        def reverse():
            with self.db.atomic() as conn:
                return FxRevaluation.reverse_due(conn, "system")
        while not self.is_closed():
            try:
                await self._run_background_write(reverse)
            except Exception as exc:
                print(f"[FX Reversal Error] {type(exc).__name__}: {exc}")
            await asyncio.sleep(3600)

    async def funding_maturity_loop(self):
        """Repay matured wholesale funding of the banks whose jurisdiction opted in (off by default; see docs/m6_alm.md)."""
        from managers.funding_maturity import process_opted_in_funding

        def process():
            with self.db.atomic() as conn:
                return process_opted_in_funding(conn, now=int(time.time()))
        while not self.is_closed():
            try:
                result = await self._run_background_write(process)
                for bank in result["banks"]:
                    if bank["failed"]:
                        print(f"[Funding Maturity] {bank['issuer']}: {len(bank['failed'])} failed, retried next run: {bank['failed'][:2]}")
            except Exception as exc:
                print(f"[Funding Maturity Error] {type(exc).__name__}: {exc}")
            await asyncio.sleep(600)

    async def setup_hook(self):
        from functions.slash_commands import SlashCommandRegistry

        self.command_registry = SlashCommandRegistry(self)
        from functions.notices import install as decorate_messages
        decorate_messages()  # everything the bot sends as bare text goes out as a decorated embed
        self.command_registry.register()
        from functions.consent_views import ConsentButton
        self.add_dynamic_items(ConsentButton)  # the consent DM's button keeps working after a restart
        self.tree.error(self.on_app_command_error)
        print(f"Prepared {len(self.tree.get_commands())} slash commands for global sync.")

    async def on_app_command_error(self, interaction, error):
        original = getattr(error, "original", error)
        if isinstance(original, RegistrationRequired):
            return
        command_name = interaction.command.name if interaction.command else "unknown"
        if isinstance(original, discord.NotFound) and getattr(original, "code", None) == 10062:
            print(f"[Expired Interaction] /{command_name} — Discord 응답 제한시간 초과")
            return
        if isinstance(original, discord.DiscordServerError):
            print(f"[Discord API {original.status}] /{command_name} — 일시적 서버 오류")
            message = (
                "⚠️ Discord 서버 응답이 일시적으로 불안정합니다. "
                "잠시 후 명령어를 다시 실행해주세요."
            )
        else:
            print(f"[Slash Command Error] /{command_name}: {original}")
            message = "❌ 명령어 처리 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
        await send_interaction_notice(interaction, message)

    async def on_ready(self):
        print(f'Logged in as {self.user} (ID: {self.user.id})')
        print('Inazina System Ready.')
        if self.user.name != 'Inazina':
            try:
                await self.user.edit(username='Inazina')
            except discord.HTTPException as exc:
                print(f'[Bot Name Update Error] {exc}')
        if not self._guild_commands_cleaned:
            try:
                from functions.command_sync import policy_command, sync_slash_commands
                guilds = list(self.guilds)
                cleared, global_count = await sync_slash_commands(self.tree, guilds, [policy_command()])
                print(f"Slash commands: {global_count} global (shown on the app profile); old per-server copies cleared on {cleared} server(s).")
                self._guild_commands_cleaned = True
            except discord.HTTPException as exc:
                print(f"[Guild Slash Command Sync Error] {exc}")
        cached_nicknames = {}
        for guild in self.guilds:
            for member in guild.members:
                if not member.bot:
                    cached_nicknames.setdefault(str(member.id), member.display_name)
        if cached_nicknames:
            await asyncio.to_thread(
                self.db.users.update_nicknames, cached_nicknames.items()
            )
        if not self._background_loops_started:
            self._background_loops_started = True
            await asyncio.to_thread(self._ensure_bank_companies)
            # Charts should not show a hole for the time the bot was off.
            await asyncio.to_thread(self._fill_price_gaps)
            print(
                "Market Price Auto-Update Loop Started "
                f"(Every {self.MARKET_UPDATE_INTERVAL_SECONDS}s)."
            )
            self.loop.create_task(self.market_update_loop(), name="market-price-worker")
            self.loop.create_task(self.financial_update_loop(), name="financial-statement-worker")
            self.loop.create_task(self.scheduled_loan_payment_loop(), name="scheduled-loan-worker")
            self.loop.create_task(self.notification_delivery_loop(), name="notification-delivery-worker")
            self.loop.create_task(self.consent_delivery_loop(), name="consent-delivery-worker")
            self.loop.create_task(self.liquidity_loop(), name="liquidity-worker")
            self.loop.create_task(self.fx_reversal_loop(), name="fx-reversal-worker")
            self.loop.create_task(self.funding_maturity_loop(), name="funding-maturity-worker")
            from functions.web_jobs import web_job_loop
            self.loop.create_task(web_job_loop(self), name="dashboard-job-worker")

    async def on_member_update(self, before, after):
        if not after.bot and before.display_name != after.display_name:
            await asyncio.to_thread(
                self.db.users.update_nickname, str(after.id), after.display_name
            )

    async def on_message(self, message):
        await self.prefix_registry.handle(message)

    def _ensure_bank_companies(self):
        """Every bank is also a 법인 with a 법인 계정; banks made while the bot was off get theirs now."""
        from managers.bank_companies import ensure_all
        try:
            with self.db.atomic() as conn:
                created = ensure_all(conn)
        except Exception as exc:
            print(f"[Bank Company Error] {exc}")
            return
        if created:
            print(f"Created 법인 and 법인 계정 for {len(created)} banks: {', '.join(created)}.")

    def _fill_price_gaps(self):
        from managers.price_gap_filler import fill_price_gaps
        try:
            with self.db.atomic(("assets",)) as conn:
                added = fill_price_gaps(conn)
        except Exception as exc:  # a failed fill must never keep the market from starting
            print(f"[Price Gap Fill Error] {exc}")
            return
        # Drawn prices never trade: resting orders only match other people's orders, as always.
        if added:
            print(f"Filled price history gaps for {len(added)} assets ({sum(added.values())} points).")

    async def financial_update_loop(self):
        """Refresh financial statements hourly and publish a read-only valuation snapshot."""
        from managers.financial_manager import FinancialManager

        finance = FinancialManager(self.db)
        loop = asyncio.get_running_loop()
        next_estimate = 0.0
        while not self.is_closed():
            try:
                if loop.time() >= next_estimate:
                    # Each issuer has its own short transaction. Holding the
                    # shared background lock would delay ticks for the full scan.
                    await asyncio.to_thread(finance.refresh_estimates)
                    next_estimate = loop.time() + 3600
                self.market_mgr.replace_stock_values(await asyncio.to_thread(finance.stock_values))
            except Exception as exc:
                print(f"[Financial Statement Worker] {type(exc).__name__}: {exc}")
            await asyncio.sleep(60)

    async def market_update_loop(self):
        """Update prices off the Discord event loop; busy DB ticks are skipped."""
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        while not self.is_closed():
            try:
                await self._run_background_write(self.market_mgr.update_prices)
                await self._run_background_write(self.order_book.process_scheduled_orders)
            except Exception as e:
                now = asyncio.get_running_loop().time()
                if now - self._last_market_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                    self._last_market_error_log = now
                    print(f"[Market Worker] {type(e).__name__}: {e}")
                    traceback.print_exception(e, limit=-8)
            next_tick += self.MARKET_UPDATE_INTERVAL_SECONDS
            delay = next_tick - loop.time()
            if delay <= 0:
                # Never enqueue catch-up ticks after a slow update.
                next_tick = loop.time()
                delay = 0
            await asyncio.sleep(delay)

    async def scheduled_loan_payment_loop(self):
        """Poll scheduled installments; interest itself is settled lazily on account access."""
        while not self.is_closed():
            try:
                try:
                    await self._run_background_write(self.market_session.process_due)
                    await self._run_background_write(self.corporate_actions.process_due)
                    dr_results = await self._run_background_write(
                        self.dr_custody_mgr.process_due_conversions
                    )
                    if dr_results["expired"]:
                        print(f"[DR Custody Worker] Expired {len(dr_results['expired'])} stale request(s).")
                    if dr_results["settled"]:
                        print(f"[DR Custody Worker] Settled {len(dr_results['settled'])} due request(s).")
                    if dr_results["failed"]:
                        raise RuntimeError(
                            f"{len(dr_results['failed'])} request(s) remain reserved for retry: "
                            f"{dr_results['failed'][:3]}"
                        )
                except Exception as exc:
                    now = asyncio.get_running_loop().time()
                    if now - self._last_product_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                        self._last_product_error_log = now
                        print(f"[Dividend/Session Worker] {type(exc).__name__}: {exc}")
                try:
                    await self._run_background_write(self.lottery_mgr.process_due)
                except Exception as exc:
                    now = asyncio.get_running_loop().time()
                    if now - self._last_product_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                        self._last_product_error_log = now
                        print(f"[Lottery Worker] {type(exc).__name__}: {exc}")
                try:
                    settlement_results = []
                    for label, settle in (('ELS',self.els_mgr.process_due),
                                          ('Futures',self.futures_mgr.settle_positions),
                                          ('Corporate Bond',self.investment_mgr.redeem_corporate_bonds),
                                          ('Swap/Wrap',self.capital_markets.process_due)):
                        try:
                            settlement_results.extend(await self._run_background_write(settle))
                            if label=='ELS' and self.els_mgr.last_settlement_errors:
                                raise ValueError(str(self.els_mgr.last_settlement_errors))
                        except Exception as exc:
                            now = asyncio.get_running_loop().time()
                            if now - self._last_product_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                                self._last_product_error_log = now
                                print(f'[{label} Worker] {type(exc).__name__}: {exc}')
                    for result in settlement_results:
                        try:
                            recipient_id = int(result["user_id"])
                            reason = {"futures_maturity": "선물 만기", "futures_liquidation": "선물 유지증거금 미달 청산",
                                      "els_early": "ELS 조기상환", "els_maturity": "ELS 만기상환",
                                      "els_maturity_loss": "ELS 만기 손실상환"}.get(result.get("reason"), "회사채 만기")
                            await self._notify(recipient_id, discord.Embed(title=f"📄 {reason}",
                                description=f"`{result['product_code']}` 정산 · 지갑 입금 **{result['net']:,} {self.db.base_currency_code()}**", color=discord.Color.gold()), "settlement")
                        except (discord.HTTPException, ValueError, TypeError):
                            pass
                except Exception as exc:
                    now = asyncio.get_running_loop().time()
                    if now - self._last_product_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                        self._last_product_error_log = now
                        print(f"[Product Worker] {type(exc).__name__}: {exc}")
                if time.time() - self._last_backup >= self.BACKUP_INTERVAL_SECONDS:
                    # Daily consistent snapshot; keeps the newest 14 in database/backups.
                    self._last_backup = time.time()
                    try:
                        from database.backup import backup_current
                        print(f"[Backup] {await asyncio.to_thread(backup_current, self.db.users.db_path)}")
                    except Exception as exc:
                        print(f"[Backup] {type(exc).__name__}: {exc}")
                try:
                    for alert in await self._run_background_write(self.capital_markets.bank_deficit_alerts):
                        await self._warn_admins(
                            "🏦 은행 본사 계좌 적자",
                            f"`{alert['issuer']}` 본사 계좌(`{alert['account']}`)가 "
                            f"**{alert['cash']:,.0f} {alert['currency']}**로 적자입니다. "
                            "IMA 성과 분배나 담보 처분 보증물량 대금이 원인일 수 있습니다. 자본 확충을 검토해주세요.")
                except Exception as exc:
                    print(f"[Bank Deficit Alert] {type(exc).__name__}: {exc}")
                try:
                    option_expirations = await self._run_background_write(
                        self.option_mgr.expire_matured
                    )
                except Exception as e:
                    option_expirations = []
                    now = asyncio.get_running_loop().time()
                    if now - self._last_option_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                        self._last_option_error_log = now
                        print(f"[Option Worker] {type(e).__name__}: {e}")
                for result in option_expirations:
                    try:
                        recipient_id = int(result["user_id"])
                        option_name = "콜" if result["option_type"] == "call" else "풋"
                        notice = discord.Embed(
                            title=("📄 옵션 작성 계약 만기" if result.get("is_writer") else "📄 옵션 만기 정산"),
                            description=(
                                f"`{result['contract_code']}` · {result['underlying_code']} "
                                f"{option_name} · 만기 주가 {result['spot_price']:,} {self.db.base_currency_code()} · "
                                f"행사가 {result['strike_price']:,} {self.db.base_currency_code()}"
                            ),
                            color=(discord.Color.default() if result["exercised"] else discord.Color.orange()),
                        )
                        notice.add_field(
                            name="행사 수량",
                            value=f"{result['exercised']:,} / {result['quantity']:,}계약",
                            inline=True,
                        )
                        if result.get("is_writer"):
                            settlement = (
                                f"행사로 배정된 계약 {result['exercised']:,}건 · "
                                "남은 주식 또는 현금 담보는 작성자에게 반환했습니다."
                            )
                        elif result["option_type"] == "call":
                            settlement = (
                                f"기초주식 {result['exercised']:,}주 인도 · "
                                f"행사대금 {result['cash_paid']:,} {self.db.base_currency_code()} 지급"
                                if result["exercised"] else "행사하지 않은 계약은 만료되었습니다."
                            )
                        else:
                            settlement = (
                                f"기초주식 {result['exercised']:,}주 인도 · "
                                f"정산 입금 {result['cash_received']:,} {self.db.base_currency_code()}"
                                if result["exercised"] else "행사하지 않은 계약은 만료되었습니다."
                            )
                        notice.add_field(name="정산", value=settlement, inline=False)
                        await self._notify(recipient_id, notice, "option_expiry")
                    except Exception as exc:
                        print(f"[Option Expiry Notice Error] {result['user_id']}: {exc}")
                bond_redemptions = await self._run_background_write(
                    self.treasury_bond_mgr.redeem_matured
                )
                for bond in bond_redemptions:
                    try:
                        recipient_id = int(bond["user_id"])
                        notice = discord.Embed(
                            title="🏛️ 국채 만기 자동 상환",
                            description=f"**{bond['name']}** 국채가 만기되어 자동 상환됐습니다.",
                            color=discord.Color.gold(),
                        )
                        notice.add_field(name="원금", value=f"{bond['principal']:,} {self.db.base_currency_code()}", inline=True)
                        notice.add_field(name="이자", value=f"{bond['interest']:,} {self.db.base_currency_code()}", inline=True)
                        notice.add_field(name="세금", value=f"{bond['tax']:,} {self.db.base_currency_code()}", inline=True)
                        notice.add_field(name="지갑 입금", value=f"**{bond['net']:,} {self.db.base_currency_code()}**", inline=False)
                        await self._notify(recipient_id, notice, "bond_redemption")
                    except (discord.HTTPException, ValueError, TypeError):
                        pass
                paid_count, missed_count, payment_notifications = await self._run_background_write(
                    self.bank_mgr.process_scheduled_loan_payments
                )
                for result in payment_notifications:
                    try:
                        recipient_id = int(result["user_id"])
                        notice = discord.Embed(
                            title="💳 대출 정기납부 결과",
                            description=f"상품: **{result['product_name']}**",
                            color=(discord.Color.default() if not result["missed_count"] else discord.Color.orange()),
                        )
                        if result["paid_count"]:
                            notice.add_field(
                                name="자동 상환",
                                value=f"{result['paid_count']}회 · {result['paid_amount']:,.0f} {self.db.base_currency_code()}",
                                inline=False,
                            )
                        if result["missed_count"]:
                            notice.add_field(
                                name="미납 및 신용 점수",
                                value=(f"미납 {result['missed_count']}회 · 연체 기록으로 신용점수가 내려갑니다. "
                                       "미납 회차를 갚으면 일부 회복되고, 기록 영향은 시간이 지나며 줄어듭니다."),
                                inline=False,
                            )
                        notice.add_field(
                            name="남은 원리금", value=f"{result['remaining']:,.0f} {self.db.base_currency_code()}", inline=False
                        )
                        await self._notify(recipient_id, notice, "loan_payment")
                    except (discord.HTTPException, ValueError, TypeError) as exc:
                        print(f"[Loan Repayment Notice Error] {result['user_id']}: {exc}")
                from managers.insolvency_manager import InsolvencyManager
                rehab_notices = await self._run_background_write(InsolvencyManager(self).process_due)
                rehab_text = {
                    "paid": ("⚖️ 회생 변제", "{week}주차 변제금을 자동으로 냈습니다.", discord.Color.green()),
                    "missed": ("⚖️ 회생 변제 미납", "잔액이 부족해 이번 주 변제금을 내지 못했습니다(누적 {missed}회). 앞으로 {left}번 더 못 내면 회생이 폐지됩니다.", discord.Color.orange()),
                    "revoked": ("⚖️ 회생 폐지", "변제금을 거듭 내지 못해 회생이 폐지되었습니다. 남은 대출이 원래대로 되살아나고 이자가 다시 붙습니다.", discord.Color.red()),
                    "completed": ("⚖️ 회생 변제 완료 · 면책", "변제계획을 모두 마쳐 남은 대출 {discharged}건이 면책되었습니다.", discord.Color.green()),
                }
                for result in rehab_notices or []:
                    try:
                        title, text, color = rehab_text[result["event"]]
                        recipient_id = int(result["user_id"])
                        await self._notify(recipient_id, discord.Embed(title=title, description=text.format(**result), color=color), "rehab")
                    except (discord.HTTPException, ValueError, TypeError, KeyError) as exc:
                        print(f"[Rehab Notice Error] {result.get('user_id')}: {exc}")
                try:
                    await self._run_background_write(self._process_notification_work)
                except Exception as exc:
                    print(f"[Notification Work Error] {type(exc).__name__}: {exc}")
                deposit_notices = await self._run_background_write(
                    self.bank_mgr.process_scheduled_deposits
                )
                for result in deposit_notices:
                    try:
                        recipient_id = int(result["user_id"])
                        notice = discord.Embed(
                            title="🐷 정기적금 자동 납입",
                            description=f"**{result['product_name']}** · `{result['account_number']}`",
                            color=(discord.Color.green() if not result["missed_count"] else discord.Color.orange()),
                        )
                        if result["paid_count"]:
                            notice.add_field(name="납입",
                                             value=f"{result['paid_count']}회 · 회당 {result['amount']:,} {result['currency']}",
                                             inline=False)
                        if result["missed_count"]:
                            notice.add_field(name="미납",
                                             value=f"{result['missed_count']}회 · 지갑이나 입출금 계열 통장의 잔액이 부족했습니다.",
                                             inline=False)
                        await self._notify(recipient_id, notice, "deposit_payment")
                    except (discord.HTTPException, ValueError, TypeError) as exc:
                        print(f"[Installment Notice Error] {result['user_id']}: {exc}")
                kind_notices = await self._run_background_write(
                    self.bank_mgr.process_account_kind_jobs
                )
                for result in kind_notices:
                    try:
                        recipient_id = int(result["user_id"])
                        if result["kind"] == "irp_credit":
                            notice = discord.Embed(
                                title="🧾 IRP 연말정산 세액공제",
                                description=(f"{result['year']}년 IRP 납입분 세액공제 "
                                             f"**{result['refund']:,} {result['currency']}**"
                                             f"(공제율 {result['percent']}%)를 지갑으로 환급했습니다."),
                                color=discord.Color.green(),
                            )
                        else:
                            lines = []
                            if result["repaid"]:
                                lines.append(f"자동 상환 {result['repaid']:,} {result['currency']}")
                            if result["interest"]:
                                lines.append(f"이번 달 이자 {result['interest']:,} {result['currency']}를 대출 잔액에 더했습니다")
                            if result["limit_cut"]:
                                lines.append(f"한도 사용률이 낮아 한도가 {result['limit_cut']:,} {result['currency']} 줄었습니다")
                            notice = discord.Embed(
                                title="💳 종합통장(마이너스) 정산",
                                description=f"`{result['account_number']}`\n" + "\n".join(lines),
                                color=discord.Color.blurple(),
                            )
                        await self._notify(recipient_id, notice, "account_notice")
                    except (discord.HTTPException, ValueError, TypeError) as exc:
                        print(f"[Account Kind Notice Error] {result['user_id']}: {exc}")
            except Exception as e:
                now = asyncio.get_running_loop().time()
                if now - self._last_loan_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                    self._last_loan_error_log = now
                    print(f"[Loan Worker] {type(e).__name__}: {e}")
                    traceback.print_exception(e, limit=-8)
            try:
                # Overdue states and credit decay advance without waiting for
                # the borrower to open their account.
                await self._run_background_write(self.bank_mgr.refresh_credit_scores)
            except Exception as e:
                now = asyncio.get_running_loop().time()
                if now - self._last_loan_error_log >= self.BACKGROUND_ERROR_LOG_INTERVAL_SECONDS:
                    self._last_loan_error_log = now
                    print(f"[Credit Worker] {type(e).__name__}: {e}")
            await asyncio.sleep(self.LOAN_PAYMENT_POLL_INTERVAL_SECONDS)

    async def ensure_user(self, user_id, nickname):
        user_id = str(user_id)
        nickname = str(nickname or user_id)
        user = self.db.users.get_user(user_id)
        if not user:
            if user_id not in BOOTSTRAP_ADMIN_IDS:
                return None
            self.db.users.register_user(
                user_id, nickname, "낙원", 1000000, role="admin"
            )
            self._record_bootstrap_admin(user_id, "(없음)", "부트스트랩 관리자 최초 등록")
            return self.db.users.get_user(user_id)
        changed = False
        if user_id in BOOTSTRAP_ADMIN_IDS and str(user["role"] or "").lower() != "admin":
            self.db.users.update_role(user_id, "admin")
            self._record_bootstrap_admin(user_id, str(user["role"] or "user"), "부트스트랩 관리자 권한 복원")
            changed = True
        if user["nickname"] != nickname:
            self.db.users.update_nickname(user_id, nickname)
            changed = True
        return self.db.users.get_user(user_id) if changed else user

    def _record_bootstrap_admin(self, user_id, old_role, reason):
        """The bootstrap administrator's role is set by the bot itself; keep it in the append-only role-change record."""
        from functions import admin_approval
        with self.db.atomic(("users", "system")) as conn:
            admin_approval.record_role_change(conn, "system:bootstrap", user_id, old_role, "admin", reason)

    async def register_user(self, user_id, nickname, guild_id):
        """Create a citizen only after they accept the registration notice."""
        user_id = str(user_id)
        nickname = str(nickname or user_id)
        role = "admin" if user_id in BOOTSTRAP_ADMIN_IDS else "user"
        from managers.currency_manager import CurrencyManager
        def register_in_transaction():
            with self.db.atomic() as conn:
                return CurrencyManager.register(conn, user_id, nickname, guild_id, role)
        created = await asyncio.to_thread(register_in_transaction)
        if not created:
            await asyncio.to_thread(self.db.users.update_nickname, user_id, nickname)
        return created
    
    async def close(self):
        # Discord closes the HTTP session before in-flight event handlers finish.
        # Close SQLite off the event loop, since a command worker may briefly own
        # the shared DB lock during Ctrl+C shutdown.
        await super().close()
        if not self._resources_closed:
            self._resources_closed = True
            await asyncio.to_thread(self.db.close)

    def run(self, token):
        super().run(token)


# Preserve integrations that imported the old class while the product is renamed.
NaconomicsBot = InazinaBot
