import { pool } from "./db.ts";
export async function assign(dept: number, id: number, head: boolean, actor: number, leaving = false) {
  const c = await pool.getConnection();
  try {
    await c.beginTransaction();
    const [[d]]: any = await c.query("SELECT name FROM departments WHERE id=? FOR UPDATE", [dept]);
    let [[space]]: any = await c.query("SELECT * FROM department_spaces WHERE department_id=?", [dept]);
    if (leaving) {
      await c.query("DELETE FROM department_members WHERE department_id=? AND member_id=?", [dept, id]);
      if (space)
        await c.query("DELETE FROM chat_members WHERE channel_id=? AND member_id=?", [space.channel_id, id]);
    } else {
      await c.query(
        "INSERT INTO department_members VALUES(?,?,?) ON DUPLICATE KEY UPDATE is_head=VALUES(is_head)",
        [dept, id, Number(head)],
      );
      if (!space) {
        const [ch]: any = await c.query("INSERT INTO chat_channels(kind,name,created_by) VALUES('group',?,?)", [
          d.name,
          actor,
        ]);
        const [folder]: any = await c.query("INSERT INTO drive_nodes(kind,name,owner_id) VALUES('folder',?,?)", [
          d.name,
          actor,
        ]);
        space = { channel_id: ch.insertId, folder_id: folder.insertId };
        await c.query("INSERT INTO department_spaces VALUES(?,?,?)", [dept, ch.insertId, folder.insertId]);
        await c.query("INSERT INTO drive_shares(node_id,department_id,permission) VALUES(?,?,'edit')", [
          folder.insertId,
          dept,
        ]);
      }
      await c.query(
        "INSERT IGNORE INTO chat_members(channel_id,member_id) SELECT ?,member_id FROM department_members WHERE department_id=?",
        [space.channel_id, dept],
      );
    }
    await c.commit();
    return { ok: true };
  } catch (e) {
    await c.rollback();
    throw e;
  } finally {
    c.release();
  }
}
