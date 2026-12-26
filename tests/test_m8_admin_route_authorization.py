"""M8 least privilege: every /internal/admin/* route in web_api/server.py must demand the admin role, and administrator
writes must leave an audit trail. Static (AST) checks, so a new route added without a guard fails here."""
import ast
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "web_api" / "server.py"
HANDLERS = {"do_GET", "do_POST", "do_PUT", "do_PATCH", "do_DELETE"}
# Calls that record the administrator's action: explicit audit rows or the admin command layer. (DBManager.admin_scope only
# re-checks the role inside the transaction; it writes no row.)
AUDIT_MARKERS = ("audit", "admin_control", "admin_approval")   # admin_approval writes its own audit rows (tests/test_m8_dual_approval.py)
# Administrator POST routes whose audit evidence is not visible statically. Each needs a reason; shrink this list, never grow it quietly.
NO_STATIC_AUDIT_EVIDENCE = {}   # emptied 2026-11-24: dr/monitor/sample now records its use

SOURCE = SERVER.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)
FUNCS = {node.name: node for node in TREE.body if isinstance(node, ast.FunctionDef)}


def strings(node):
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def requires_admin(statements):
    for statement in statements:
        for node in ast.walk(statement):
            if isinstance(node, ast.Compare) and any(isinstance(c, ast.Constant) and c.value == "admin" for c in [node.left, *node.comparators]):
                return True
    return False


def handler_functions():
    for cls in (n for n in ast.walk(TREE) if isinstance(n, ast.ClassDef)):
        for item in cls.body:
            if isinstance(item, ast.FunctionDef) and item.name in HANDLERS:
                yield item


def admin_routes(handler):
    """Yield (if-node, admin-guarded-by-ancestor) for each branch whose condition names an /internal/admin path."""
    def visit(node, guarded):
        if isinstance(node, ast.If) and any(s.startswith("/internal/admin") for s in strings(node.test)):
            yield node, guarded
            inner = guarded or requires_admin(node.body)
            for child in node.body:
                yield from visit(child, inner)
            for child in node.orelse:
                yield from visit(child, guarded)
            return
        for child in ast.iter_child_nodes(node):
            yield from visit(child, guarded)
    yield from visit(handler, False)


def route_name(branch):
    return next(s for s in strings(branch.test) if s.startswith("/internal/admin"))


def test_admin_routes_exist_for_get_and_post():
    counts = {h.name: sum(1 for _ in admin_routes(h)) for h in handler_functions()}
    assert counts.get("do_GET", 0) >= 30 and counts.get("do_POST", 0) >= 25, counts


def test_every_admin_route_requires_admin_role():
    unguarded = []
    for handler in handler_functions():
        for branch, guarded in admin_routes(handler):
            if not guarded and not requires_admin(branch.body):
                unguarded.append(f"{handler.name}:{branch.lineno} {route_name(branch)}")
    assert not unguarded, "admin route without an admin role check: " + "; ".join(unguarded)


def test_admin_routes_answer_admin_required_to_other_roles():
    for handler in handler_functions():
        for branch, guarded in admin_routes(handler):
            if guarded:
                continue
            assert "admin_required" in strings(ast.Module(body=branch.body, type_ignores=[])), f"{handler.name}:{branch.lineno} {route_name(branch)}"


def _calls(node):
    called = {getattr(c.func, "id", None) for c in ast.walk(node) if isinstance(c, ast.Call)} - {None}
    # also functions picked first and called through a variable (runner = a if national else b)
    return called | {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in FUNCS}


def _audited(names, depth=3, seen=None):
    seen = seen if seen is not None else set()
    for name in names:
        if name in seen or name not in FUNCS or name == "domain":   # domain() only builds the managers; reaching it proves nothing
            continue
        seen.add(name)
        text = ast.get_source_segment(SOURCE, FUNCS[name]).lower()
        if any(marker in text for marker in AUDIT_MARKERS) or (depth and _audited(_calls(FUNCS[name]), depth - 1, seen)):
            return True
    return False


def test_admin_writes_leave_audit_evidence():
    post = next(h for h in handler_functions() if h.name == "do_POST")
    missing = {}
    for branch, _ in admin_routes(post):
        text = ast.get_source_segment(SOURCE, branch).lower()
        if any(marker in text for marker in AUDIT_MARKERS) or _audited(_calls(ast.Module(body=branch.body, type_ignores=[]))):
            continue
        missing[route_name(branch)] = branch.lineno
    assert set(missing) <= set(NO_STATIC_AUDIT_EVIDENCE), f"new admin write without audit evidence: {sorted(set(missing) - set(NO_STATIC_AUDIT_EVIDENCE))}"


def post_units():
    """Every separately dispatched admin write: (name, statements). The grouped ``parts`` block counts once per sub-route."""
    post = next(h for h in handler_functions() if h.name == "do_POST")
    for branch, _ in admin_routes(post):
        grouped = next((n for n in branch.body if isinstance(n, ast.If) and "parts" in ast.unparse(n.test)), None)
        if grouped is None:
            yield "|".join(s for s in strings(branch.test) if s.startswith("/internal/admin")), branch.body
            continue
        while isinstance(grouped, ast.If):
            yield ast.unparse(grouped.test), grouped.body
            grouped = grouped.orelse[0] if len(grouped.orelse) == 1 else None


def action_names(where):
    """The ``action == "x"`` / ``action in (...)`` values that a route or an action function dispatches on."""
    if where in FUNCS:
        branch = FUNCS[where]
    else:
        post = next(h for h in handler_functions() if h.name == "do_POST")
        branch = next(b for b, _ in admin_routes(post) if route_name(b) == where)
    names = set()
    for node in ast.walk(branch):
        if isinstance(node, ast.Compare) and ast.unparse(node.left) in ("action", "payload.get('action')"):
            names.update(strings(node.comparators[0]))
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "shapes" and isinstance(node.value, ast.Dict):
            names.update(key.value for key in node.value.keys)
    return names


# Sub-routes whose audit row is written outside server.py: name -> (file, text that writes it).
AUDITED_IN_MANAGER = {
    "parts == ['companies', 'identity']": ("functions/admin_prefix.py", "'national.login'"),
    "len(parts) == 2 and parts[0] == 'companies'": ("functions/company_actions.py", 'bot.admin_control._audit(conn, actor, "company." + command'),
    "len(parts) == 2 and parts[0] == 'warnings'": ("managers/trading_warning_manager.py", '"warning.set"'),
    "len(parts) == 2 and parts[0] == 'naturalization'": ("managers/naturalization_manager.py", 'f"naturalization.{status}"'),
}


def _leaves_evidence(statements):
    module = ast.Module(body=statements, type_ignores=[])
    return any(marker in ast.unparse(module).lower() for marker in AUDIT_MARKERS) or _audited(_calls(module))


def test_each_admin_sub_route_leaves_its_own_audit_evidence():
    missing = [name for name, body in post_units() if name not in AUDITED_IN_MANAGER and not _leaves_evidence(body)]
    assert not missing, f"admin write without audit evidence: {missing}"
    for name, (path, text) in AUDITED_IN_MANAGER.items():
        assert text in (SERVER.parents[1] / path).read_text(encoding="utf-8"), (name, path)


def test_reaching_the_domain_objects_is_not_audit_evidence():
    assert not _leaves_evidence(ast.parse("domain().market_session.control(actor, action)").body)
    assert _leaves_evidence(ast.parse("audit_admin_access(actor, 'x', {})").body)


# Admin writes that do NOT need a second administrator (functions/admin_approval.py lists the ones that do). A new route, sub-route,
# action or command fails the test below until it is given a risk key or a line here with the reason.
USERS = "/internal/admin/users/"
NOT_HIGH_RISK = {
    # accounts and logins created for a country or company the administrator can already act for ($login)
    "/internal/admin/companies/login": "법인 로그인 계정 생성", "/internal/admin/users/country-account": "국가 로그인 계정 생성",
    "/internal/admin/dr/voting-meetings": "의결 기록일 스냅샷", "/internal/admin/dr/voting-agenda": "의안 등록", "/internal/admin/dr/voting-window": "투표 기간 설정",
    "/internal/admin/dr/dividend-tax/rules": "원천징수 규칙 등록(적용일 지정, 기존 지급은 바꾸지 않음)",
    "/internal/admin/dr/custody-instructions/settle|/internal/admin/dr/custody-instructions/cancel|/internal/admin/dr/custody-instructions/reject":
        "회원이 요청한 DR 전환의 처리",
    "/internal/admin/prepayment-mode": "새 계약의 중도상환 방식", "/internal/admin/product-rate-schedule": "새 계약의 금리 일정",
    "/internal/admin/rate-rules": "적용일 지정 최고금리 규칙 추가", "/internal/admin/dr/monitor/sample": "편차 표본 기록",
    "/internal/admin/documents/": "약관·정책 문서(자체 확인·공지 절차)", "/internal/admin/board/": "게시판 운영",
    "/internal/admin/market": "장 열기·닫기", "/internal/admin/events": "시장 이벤트", "/internal/admin/funds": "펀드 생성",
    "/internal/admin/funds/": "펀드 운용 주문(시장 가격 규칙 안)", "/internal/admin/login-as": "국가·법인 계정 대리 로그인(감사, 위협모델 T-10 잔여)",
    "/internal/admin/instruments/": "종목 상태·정보 수정",
    "parts == ['organizations']": "조직 설정", "parts == ['products']": "상품 정의 저장",
    "len(parts) == 3 and parts[0] == 'products' and (parts[2] == 'delete')": "상품 삭제(정산 없는 비활성화)",
    "len(parts) == 2 and parts[0] == 'exchanges'": "거래소 설정", "parts == ['companies', 'identity']": "국가 명의 전환",
    "len(parts) == 3 and parts[0] == 'companies' and (parts[2] == 'secondary-listings')": "2차상장 설정",
    "len(parts) == 3 and parts[0] == 'companies' and (parts[2] == 'trading-status')": "거래정지·재개",
    "len(parts) == 2 and parts[0] == 'warnings'": "거래경고", "len(parts) == 3 and parts[0] == 'logs' and (parts[2] == 'delete')": "로그 항목 삭제",
    "parts == ['feedback', 'delete']": "의견 삭제", "len(parts) == 2 and parts[0] == 'feedback'": "의견 처리",
    "len(parts) == 2 and parts[0] == 'naturalization'": "회원이 신청한 귀화 심사",
    "parts == ['banks']": "은행 등록", "len(parts) == 2 and parts[0] == 'banks'": "은행 금리 산정 계수·비율(금액 잔액 아님)",
    "len(parts) == 3 and parts[:2] == ['court', 'policies']": "회생·파산 정책값",
}
# Routes or sub-routes that need a second person for some requests: name -> one such request.
HIGH_RISK_UNITS = {
    "/internal/admin/recovery-waterfall": ("/internal/admin/recovery-waterfall", {"action": "post"}),
    "/internal/admin/guarantor": ("/internal/admin/guarantor", {"action": "claim"}),
    "/internal/admin/deposit-insurance-fund": ("/internal/admin/deposit-insurance-fund", {"action": "set_policy"}),
    "/internal/admin/approvals": ("/internal/admin/approvals", {"action": "set_switch", "enabled": False}),
    "/internal/admin/bank-journal/reconstruct-wallet": ("/internal/admin/bank-journal/reconstruct-wallet", {}),
    "/internal/admin/bank-journal/close": ("/internal/admin/bank-journal/close", {}),
    "/internal/admin/funding": ("/internal/admin/funding", {"action": "draw"}),
    "/internal/admin/compliance": ("/internal/admin/compliance", {"action": "loan_charge_off"}),
    "/internal/admin/accounting-close": ("/internal/admin/accounting-close", {"action": "transfer"}),
    "/internal/admin/liquidity": ("/internal/admin/liquidity", {"action": "provision"}),
    "/internal/admin/db/tables/": ("/internal/admin/db/tables/t/rows", {}),
    "/internal/admin/commands": ("/internal/admin/commands", {"command": "잔고수정"}),
    "len(parts) == 3 and parts[0] == 'products' and (parts[2] == 'status')": ("/internal/admin/products/p/status", {"terminate": True}),
    "len(parts) == 2 and parts[0] == 'countries'": ("/internal/admin/countries/n", {"action": "treasury"}),
    "len(parts) == 3 and parts[0] == 'companies' and (parts[2] == 'share-actions')": ("/internal/admin/companies/c/share-actions", {"action": "issue_shares"}),
    "len(parts) == 3 and parts[0] == 'companies' and (parts[2] == 'journal')": ("/internal/admin/companies/c/journal", {"action": "entry"}),
    "len(parts) == 2 and parts[0] == 'companies'": ("/internal/admin/companies/c", {"command": "송금"}),
    "len(parts) == 2 and parts[0] == 'court'": ("/internal/admin/court/1", {"status": "approved"}),
    "len(parts) == 2 and parts[0] == 'user'": ("/internal/admin/user/u", {"changes": {"cash": "1"}}),
    "len(parts) == 3 and parts[0] == 'user' and (parts[2] == 'web')": ("/internal/admin/user/u/web", {"action": "password"}),
    USERS: (USERS + "u", {"role": "admin"}),
}
# Multi-action routes: every action is classified (True = needs a second person).
ACTIONS = {
    "/internal/admin/compliance": {
        "kyc_review": False, "kyc_expire_due": False, "aml_rule": False, "aml_review": False, "credit_risk_scenarios": False,
        "loan_credit_support": False, "credit_risk_policy": False, "loan_future_commitment": False, "loan_collateral_recovery": False,
        "contract_rate_reset_preview": False, "charged_off_waterfall_preview": False, "recovery_waterfall_preview": False,
        "recovery_curve_preview": False, "prudential_parameter_set": True, "ftp_rate_apply": True, "ftp_rate_revert": True,
        "loan_charge_off": True, "loan_chargeoff_recovery": True},
    "/internal/admin/guarantor": {"register": False, "claim": True},
    "/internal/admin/deposit-insurance-fund": {"set_backstop_policy": True, "cover_shortfall": True, "set_policy": True,
                                               "collect_premium": True, "record_payouts": True},
    "/internal/admin/funding": {"set_limit": True, "draw": True, "repay": True, "process_due": True},
}


def test_every_admin_write_is_classified_for_two_person_approval():
    from functions.admin_approval import risk_action
    units = {name for name, _ in post_units()}
    classified = set(NOT_HIGH_RISK) | set(HIGH_RISK_UNITS)
    assert units - classified == set(), "classify the new admin write (functions/admin_approval.py)"
    assert classified - units == set(), "classification names a route that no longer exists"
    assert not set(NOT_HIGH_RISK) & set(HIGH_RISK_UNITS)
    for name, (path, payload) in HIGH_RISK_UNITS.items():
        assert risk_action(path, payload), name


def test_every_action_of_a_multi_action_route_is_classified():
    from functions.admin_approval import risk_action
    for route, expected in ACTIONS.items():
        assert action_names(route) == set(expected), (route, action_names(route) ^ set(expected))
        for action, high in expected.items():
            key = risk_action(route, {"action": action, "key": "ftp_apply_enabled"})
            assert bool(key) is high, (route, action, key)


# Text commands that change settings, products or reviews but move no money, shares or ledger balances.
NOT_MONEY_COMMANDS = {
    "상품수정", "상품가격수정", "상품생성", "상품삭제", "등록", "도박확률", "도박리턴값", "서버설치", "소수점거래관리", "상품이율수정", "시장분위기",
    "상품분위기", "복권당첨번호보기", "복권당첨번호변경", "세율", "소득세율", "환율수정", "국가생성", "복권가격설정", "금리수정", "시장금리수정",
    "법정최고이자수정", "정기배당수정", "정기배당활성", "휴장", "개장", "장일시정지", "장재개", "서킷브레이커", "사이드카", "거래경고", "귀화심사",
    "KYC심사", "AML경보",
}


def test_every_text_command_is_classified():
    from functions.admin_approval import MONEY_COMMANDS
    from managers.admin_commands_manager import COMMANDS
    assert COMMANDS == set(MONEY_COMMANDS) | NOT_MONEY_COMMANDS, COMMANDS ^ (set(MONEY_COMMANDS) | NOT_MONEY_COMMANDS)
    assert not set(MONEY_COMMANDS) & NOT_MONEY_COMMANDS


# Action functions behind a route: function -> (a path that reaches it, {action: needs a second person}).
FUNCTION_ACTIONS = {
    "admin_country_action": ("/internal/admin/countries/n", {"create": False, "delete": True, "rates": False, "market_rate": False,
                                                             "macro_indicators": False, "treasury": True}),
    "admin_company_share_action": ("/internal/admin/companies/c/share-actions",
                                   {"retire_issuance": False, "issue_shares": True, "record_resolution": False, "execute": True}),
    "admin_company_journal_action": ("/internal/admin/companies/c/journal",
                                     {"entry": True, "reverse": True, "configure": False, "estimate": False, "close": True}),
    "liquidity_action": ("/internal/admin/liquidity", {"add": False, "remove": False, "profile": False, "strategy": False, "enable": False,
                                                       "provision": True}),
}


def test_every_action_behind_an_action_function_is_classified():
    from functions.admin_approval import risk_action
    for function, (path, expected) in FUNCTION_ACTIONS.items():
        assert action_names(function) == set(expected), (function, action_names(function) ^ set(expected))
        for action, high in expected.items():
            assert bool(risk_action(path, {"action": action})) is high, (function, action)


def test_web_text_commands_are_audited_and_passwords_are_masked():
    for name, action in (("run_admin_command", "admin_command"), ("run_national_command", "national_command")):
        text = ast.get_source_segment(SOURCE, FUNCS[name])
        assert f'else "{action}"' in text and "audit_admin_access(actor, kind," in text, name
    assert '"***" if "비밀번호"' in ast.get_source_segment(SOURCE, FUNCS["run_national_command"])


def test_the_database_editor_hides_approval_evidence_and_login_sessions():
    hidden = next(n for n in TREE.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "DB_EDITOR_HIDDEN")
    assert {"admin_approval_requests", "admin_approval_decisions", "admin_approval_uses", "admin_role_changes",
            "oidc_store", "web_auth_credentials", "admin_audit"} <= set(strings(hidden.value))


def test_sensitive_admin_reads_are_audited():
    """Reads of user lists, funding and ALM record who looked (audit_admin_access). Login history and the audit log itself are read with a trail too."""
    text = SOURCE
    for route in ("/internal/admin/users", "/internal/admin/funding-cashflow", "/internal/admin/funding", "/internal/admin/alm",
                  "/internal/admin/login-history", "/internal/admin/audit"):
        get = next(h for h in handler_functions() if h.name == "do_GET")
        branch = next(b for b, _ in admin_routes(get) if route_name(b) == route)
        assert "audit_admin_access" in ast.get_source_segment(text, branch), route
