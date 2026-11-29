"""Market flow log listing and deletion against the PostgreSQL schema."""
import tempfile
from pathlib import Path

from database import DatabaseManager
from database.db_manager import DBManager
from web_api import server


def test_market_flow_logs_are_listed_and_selected_rows_deleted():
    previous = DBManager.database_dir
    with tempfile.TemporaryDirectory() as root:
        DBManager.database_dir = Path(root)
        db = DatabaseManager()
        try:
            db.users.create_user('flow-admin', '관리자', '낙원', 0, 'admin')
            db.system.execute(
                "INSERT INTO market_auto_target_history(asset_code,anchor_price,target_price,start_epoch,end_epoch) "
                "VALUES ('FLOW_A',100,110,0,10),('FLOW_B',100,90,0,10)"
            )
            rows = server.admin_market_flows()
            assert [row['asset_code'] for row in rows] == ['FLOW_B', 'FLOW_A']
            assert abs(rows[1]['change_percent'] - 10) < 1e-9
            server.admin_log_delete('flow-admin', 'flows', {'ids': [rows[0]['history_id']]})
            assert [row['asset_code'] for row in server.admin_market_flows()] == ['FLOW_A']
            assert db.system.execute_one(
                "SELECT COUNT(*) FROM admin_audit WHERE action='log.flows.delete'"
            )[0] == 1
            server.admin_log_delete('flow-admin', 'flows', {'all': True})
            assert server.admin_market_flows() == []
            assert db.system.execute_one(
                "SELECT COUNT(*) FROM admin_audit WHERE action='log.flows.delete'"
            )[0] == 2
        finally:
            db.close()
            DBManager.database_dir = previous
