package inazina;

import com.google.gson.*;
import java.net.URI;
import java.net.http.*;
import java.nio.file.*;
import java.time.Duration;
import java.util.*;
import java.util.function.Consumer;
import org.bukkit.*;
import org.bukkit.command.*;
import org.bukkit.entity.Player;
import org.bukkit.event.*;
import org.bukkit.event.entity.PlayerDeathEvent;
import org.bukkit.event.inventory.*;
import org.bukkit.event.player.*;
import org.bukkit.inventory.*;
import org.bukkit.inventory.meta.ItemMeta;
import org.bukkit.persistence.PersistentDataType;
import org.bukkit.plugin.java.JavaPlugin;

public final class ShopPlugin extends JavaPlugin implements Listener {
    private final HttpClient client=HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(3)).build();
    private final Gson gson=new Gson();
    private final Map<UUID,Menu> menus=new HashMap<>();
    private final Map<UUID,Trade> trades=new HashMap<>();
    private final Map<UUID,UUID> invites=new HashMap<>();
    private final Set<UUID> linked=new HashSet<>();
    private final Set<Path> sending=new HashSet<>();
    private NamespacedKey key;
    private String token;
    private long newsCursor;
    private Path queue;
    private record Menu(Inventory inv,Map<Integer,Runnable> clicks){}
    private record Choice(ItemStack icon,Runnable click){}
    private static String str(JsonObject o,String k){return o.get(k).getAsString();}
    private static int num(JsonObject o,String k){return o.get(k).getAsInt();}
    private static JsonObject request(String action,Player p){
        JsonObject o=new JsonObject();
        o.addProperty("action",action);
        o.addProperty("requestId",UUID.randomUUID().toString());
        if(p!=null)o.addProperty("player",p.getUniqueId().toString());
        return o;
    }
    @Override public void onEnable(){
        token=System.getenv("INAZINA_SHOP_GAME_TOKEN");
        if(token==null||token.length()<32||!Bukkit.getOnlineMode()){
            getLogger().severe("Requires online-mode and INAZINA_SHOP_GAME_TOKEN (32+ characters)");
            Bukkit.getPluginManager().disablePlugin(this);return;
        }
        key=new NamespacedKey(this,"asset");
        queue=getDataFolder().toPath().resolve("pending");
        try{Files.createDirectories(queue);}catch(Exception e){throw new IllegalStateException(e);}
        Bukkit.getPluginManager().registerEvents(this,this);
        Bukkit.getScheduler().runTaskTimer(this,()->{
            JsonObject day=request("day",null);
            day.addProperty("day",Bukkit.getWorlds().get(0).getFullTime()/24000);
            day.addProperty("since",newsCursor);
            call(null,day,r->{
                long until=r.get("until").getAsLong();
                if(until<=newsCursor)return;
                newsCursor=until;
                for(JsonElement id:r.getAsJsonArray("listeners")){
                    Player listener=Bukkit.getPlayer(UUID.fromString(id.getAsString()));
                    if(listener!=null)for(JsonElement news:r.getAsJsonArray("messages"))
                        listener.sendMessage("[강화] "+news.getAsString());
                }
            },()->{});
            try(var paths=Files.list(queue)){
                paths.filter(f->f.toString().endsWith(".json")).limit(50).forEach(this::retry);
            }catch(Exception e){getLogger().warning(e.toString());}
        },20,200);
        Bukkit.getOnlinePlayers().forEach(this::check);
    }
    private void call(Player p,JsonObject body,Consumer<JsonObject> done,Runnable failed){
        String url=getConfig().getString("url","http://127.0.0.1:4313/internal/shop/game");
        HttpRequest r=HttpRequest.newBuilder(URI.create(url)).timeout(Duration.ofSeconds(12))
            .header("x-shop-token",token).header("Content-Type","application/json")
            .POST(HttpRequest.BodyPublishers.ofString(body.toString())).build();
        client.sendAsync(r,HttpResponse.BodyHandlers.ofString()).whenComplete((reply,error)->{
            if(!isEnabled())return;
            Bukkit.getScheduler().runTask(this,()->{
                JsonObject result=null;
                if(error==null)try{result=JsonParser.parseString(reply.body()).getAsJsonObject();}catch(Exception ignored){}
                if(result==null||reply.statusCode()!=200){
                    failed.run();
                    String why=result!=null&&result.has("error")?str(result,"error"):"상점 서버 연결 실패";
                    if(p!=null&&p.isOnline())p.sendMessage(why);
                    else if(!body.get("action").getAsString().equals("view"))getLogger().warning(why);
                    return;
                }
                done.accept(result);
            });
        });
    }
    private void send(Player p,JsonObject b,Consumer<JsonObject> done){
        call(p,b,r->{if(p.isOnline()){linked.add(p.getUniqueId());done.accept(r);}},()->{});
    }
    private void check(Player p){
        call(null,request("view",p),r->{if(p.isOnline())linked.add(p.getUniqueId());},()->{});
    }
    @EventHandler public void join(PlayerJoinEvent e){check(e.getPlayer());}
    @EventHandler public void quit(PlayerQuitEvent e){
        UUID id=e.getPlayer().getUniqueId();linked.remove(id);menus.remove(id);invites.remove(id);invites.values().removeIf(id::equals);
        Trade t=trades.get(id);if(t!=null)t.cancel();
    }
    private ItemStack icon(Material m,String title,String... lore){
        ItemStack stack=new ItemStack(m);
        ItemMeta meta=stack.getItemMeta();
        meta.setDisplayName(title);meta.setLore(Arrays.asList(lore));stack.setItemMeta(meta);return stack;
    }
    private Material material(JsonObject p){
        Material m=Material.matchMaterial(str(p,"mc"));
        return m!=null&&m.isItem()&&!m.isAir()?m:Material.PAPER;
    }
    private void show(Player p,String title,List<Choice> list,int page,Runnable back){
        if(!p.isOnline())return;
        Inventory inv=Bukkit.createInventory(null,54,title);
        Map<Integer,Runnable> clicks=new HashMap<>();
        int first=page*45;
        for(int i=first;i<Math.min(first+45,list.size());i++){
            inv.setItem(i-first,list.get(i).icon());clicks.put(i-first,list.get(i).click());
        }
        if(page>0){inv.setItem(45,icon(Material.ARROW,"이전"));clicks.put(45,()->show(p,title,list,page-1,back));}
        if(back!=null){inv.setItem(49,icon(Material.BARRIER,"돌아가기"));clicks.put(49,back);}
        if(first+45<list.size()){inv.setItem(53,icon(Material.ARROW,"다음"));clicks.put(53,()->show(p,title,list,page+1,back));}
        p.openInventory(inv);menus.put(p.getUniqueId(),new Menu(inv,clicks));
    }
    @EventHandler public void click(InventoryClickEvent e){
        Menu menu=menus.get(e.getWhoClicked().getUniqueId());
        if(menu==null||!menu.inv().equals(e.getView().getTopInventory()))return;
        e.setCancelled(true);
        Runnable run=menu.clicks().get(e.getRawSlot());
        if(run!=null)Bukkit.getScheduler().runTask(this,()->{
            if(menus.get(e.getWhoClicked().getUniqueId())==menu)run.run();
        });
    }
    @EventHandler public void drag(InventoryDragEvent e){
        if(menus.containsKey(e.getWhoClicked().getUniqueId()))e.setCancelled(true);
    }
    @EventHandler public void close(InventoryCloseEvent e){menus.remove(e.getPlayer().getUniqueId());}
    @EventHandler public void npc(PlayerInteractEntityEvent e){
        if(e.getHand()==EquipmentSlot.HAND&&e.getRightClicked().getScoreboardTags().contains("inazina_locker")){
            e.setCancelled(true);open(e.getPlayer(),"npc","");
        }
    }
    private void open(Player player,String mode,String category){
        send(player,request("view",player),view->{
            List<Choice> options=new ArrayList<>();
            Map<String,JsonObject> products=new LinkedHashMap<>();
            Set<String> categories=new LinkedHashSet<>();
            for(JsonElement el:view.getAsJsonArray("products")){
                JsonObject p=el.getAsJsonObject();products.put(str(p,"id"),p);
                if(!mode.equals("shop")||!p.get("active").getAsBoolean())continue;
                String cat=str(p,"category");
                if(category.isEmpty()){
                    if(categories.add(cat))options.add(new Choice(icon(Material.CHEST,cat),()->open(player,"shop",cat)));
                }else if(cat.equals(category)){
                    String price=str(p,"price")+" "+str(view,"currency");
                    ItemStack item=icon(material(p),str(p,"name"),price,str(p,"description"),
                        str(p,"supply").equals("unlimited")?"상시 판매":"남은 수량 "+str(p,"stock"));
                    options.add(new Choice(item,()->show(player,"구매 확인",List.of(new Choice(
                        icon(Material.EMERALD,"구매 · "+price,str(p,"name"),"보관함으로 지급"),()->{
                            player.closeInventory();
                            JsonObject b=request("buy",player);b.add("id",p.get("id"));b.add("version",p.get("version"));
                            send(player,b,r->player.sendMessage("구매 완료 · 보관함을 확인하세요."));
                        })),0,()->open(player,mode,category))));
                }
            }
            if(!mode.equals("shop"))for(JsonElement el:view.getAsJsonArray("assets")){
                JsonObject a=el.getAsJsonObject(),p=products.get(str(a,"product"));
                if(p==null)continue;
                String name=str(p,"name")+" +"+str(a,"level");
                ItemStack item=icon(material(p),name,str(p,"description"),"수령 방식 "+str(p,"delivery"));
                if(mode.equals("reinforce")){
                    if(num(a,"level")<p.getAsJsonArray("rules").size())
                        options.add(new Choice(item,()->boosts(player,p,a,products,view)));
                }else if(mode.equals("exchange")){
                    Trade t=trades.get(player.getUniqueId());
                    if(t!=null)options.add(new Choice(item,()->t.offer(player,a,name)));
                }else options.add(new Choice(item,()->claim(player,p,a,mode)));
            }
            if(mode.equals("exchange")){
                Trade t=trades.get(player.getUniqueId());if(t==null)return;
                int shown=t.revision;options.add(0,new Choice(icon(Material.EMERALD,"교환 수락",t.summary()),()->t.accept(player,shown)));
                options.add(1,new Choice(icon(Material.BARRIER,"교환 취소"),t::cancel));
            }
            show(player,switch(mode){case "shop"->category.isEmpty()?"상점":category;case "exchange"->"교환 · 아이템 선택";case "reinforce"->"강화";default->"보관함";},
                options,0,category.isEmpty()?null:()->open(player,mode,""));
        });
    }
    private void claim(Player p,JsonObject product,JsonObject a,String via){
        Material type=Material.matchMaterial(str(product,"mc"));
        if(type==null||type.isAir()||!type.isItem()){p.sendMessage("관리자에게 아이템 코드 확인을 요청하세요.");return;}
        if(p.getInventory().firstEmpty()<0){p.sendMessage("인벤토리 공간이 부족합니다.");return;}
        p.closeInventory();
        JsonObject b=request("claim",p);b.add("id",a.get("id"));b.addProperty("via",via);b.add("version",product.get("version"));
        JsonObject recovery=request("recover",p);
        recovery.add("claim",b.get("requestId"));recovery.add("id",a.get("id"));
        call(p,b,r->{
            if(!r.has("item"))return;
            if(!p.isOnline()||p.getInventory().firstEmpty()<0){
                queue(recovery);return;
            }
            JsonObject actual=r.getAsJsonObject("product");
            ItemStack item=icon(material(actual),str(actual,"name")+" +"+str(r.getAsJsonObject("item"),"level"),str(actual,"description"));
            ItemMeta meta=item.getItemMeta();meta.getPersistentDataContainer().set(key,PersistentDataType.STRING,str(a,"id"));
            item.setItemMeta(meta);p.getInventory().setItem(p.getInventory().firstEmpty(),item);
        },()->queue(recovery));
    }
    private void boosts(Player player,JsonObject product,JsonObject target,Map<String,JsonObject> products,JsonObject view){
        List<Choice> options=new ArrayList<>();
        options.add(new Choice(icon(Material.ANVIL,"보조 아이템 없이 강화"),()->forge(player,product,target,null,null)));
        for(JsonElement el:view.getAsJsonArray("assets")){
            JsonObject item=el.getAsJsonObject(),bonus=products.get(str(item,"product"));
            if(bonus==null||target.equals(item)||str(bonus,"bonus").equals("none"))continue;
            if(str(product,"mode").equals("rhythm")&&!str(bonus,"bonus").equals("protect"))continue;
            options.add(new Choice(icon(material(bonus),str(bonus,"name"),str(bonus,"description")),
                ()->forge(player,product,target,item,bonus)));
        }
        show(player,"보조 아이템 선택",options,0,()->open(player,"reinforce",""));
    }
    private void forge(Player p,JsonObject product,JsonObject a,JsonObject extra,JsonObject bonus){
        boolean rhythm=str(product,"mode").equals("rhythm");
        JsonObject rule=product.getAsJsonArray("rules").get(num(a,"level")).getAsJsonObject();
        long raw=num(rule,"success")+(long)num(a,"misses")*num(rule,"step");
        if(bonus!=null){
            if(str(bonus,"bonus").equals("add"))raw+=num(bonus,"boost");
            if(str(bonus,"bonus").equals("multiply"))raw=raw*(10000+num(bonus,"boost"))/10000;
        }
        int chance=(int)Math.min(10000-num(rule,"breakChance"),raw);
        if(num(rule,"pity")>0&&num(a,"misses")+1>=num(rule,"pity"))chance=10000;
        int broken=(chance==10000&&!rhythm)||(bonus!=null&&str(bonus,"bonus").equals("protect"))?0:num(rule,"breakChance");
        ItemStack icon=icon(Material.ANVIL,str(product,"name")+" 강화",
            "비용 "+str(rule,"cost")+" · 재료 "+str(rule,"count")+"개",
            rhythm?"1초 간격 4회 ±"+str(rule,"window")+"ms":"기본 성공 "+num(rule,"success")/100.0+"% · 적용 "+chance/100.0+"%",
            "기본 파괴 "+num(rule,"breakChance")/100.0+"%",
            rhythm?"실패 시 파괴 "+broken/100.0+"%":"실패 "+(10000-chance-broken)/100.0+"% · 파괴 "+broken/100.0+"%",
            "실패 시 "+str(rule,"drop")+"단계 하락");
        show(p,"강화 확인",List.of(new Choice(icon,()->attempt(p,product,a,rhythm,extra))),0,()->open(p,"reinforce",""));
    }
    private void attempt(Player p,JsonObject product,JsonObject a,boolean start,JsonObject extra){
        p.closeInventory();
        JsonObject b=request(start?"start":"enhance",p);
        b.add("id",a.get("id"));b.add("level",a.get("level"));b.add("version",product.get("version"));
        if(extra!=null)b.add("bonus",extra.get("id"));
        p.playSound(p.getLocation(),Sound.BLOCK_ANVIL_USE,0.6f,1f);
        send(p,b,r->{
            if(r.has("beat"))show(p,"1초마다 클릭",List.of(new Choice(icon(Material.NOTE_BLOCK,"박자 "+str(r,"beat")+" / 4"),()->attempt(p,product,a,false,extra))),0,null);
            else p.sendMessage(str(r,"message"));
        });
    }
    private final class Trade{
        final Player a,b;
        final Map<Player,Map<String,String>> offers=new HashMap<>();
        final Map<String,Integer> levels=new HashMap<>();
        final Set<Player> ready=new HashSet<>();
        boolean ended;
        int revision;
        Trade(Player a,Player b){
            this.a=a;this.b=b;
            for(Player p:List.of(a,b)){offers.put(p,new LinkedHashMap<>());trades.put(p.getUniqueId(),this);}
            refresh();
            Bukkit.getScheduler().runTaskLater(ShopPlugin.this,this::cancel,2400);
        }
        String[] summary(){
            return new String[]{a.getName()+": "+String.join(", ",offers.get(a).values()),
                b.getName()+": "+String.join(", ",offers.get(b).values()),"수락 "+ready.size()+"/2"};
        }
        void refresh(){
            for(Player p:List.of(a,b))open(p,"exchange","");
        }
        void offer(Player p,JsonObject item,String title){
            if(ended)return;
            String id=str(item,"id");Map<String,String> own=offers.get(p);
            if(own.remove(id)==null){own.put(id,title);levels.put(id,num(item,"level"));}
            revision++;ready.clear();refresh();
        }
        void accept(Player p,int shown){
            if(ended||shown!=revision){p.sendMessage("거래 목록이 변경되었습니다.");return;}
            if(offers.get(a).isEmpty()&&offers.get(b).isEmpty())return;
            ready.add(p);
            if(ready.size()<2){refresh();return;}
            finish();
            JsonObject body=request("exchange",a);
            body.addProperty("other",b.getUniqueId().toString());
            body.add("give",gson.toJsonTree(offers.get(a).keySet()));
            body.add("receive",gson.toJsonTree(offers.get(b).keySet()));
            body.add("levels",gson.toJsonTree(levels));
            call(a,body,r->{a.sendMessage(str(r,"message"));b.sendMessage(str(r,"message"));},()->b.sendMessage("교환 결과를 보관함에서 확인하세요."));
        }
        void finish(){
            ended=true;
            for(Player p:List.of(a,b)){trades.remove(p.getUniqueId());p.closeInventory();}
        }
        void cancel(){
            if(!ended){finish();a.sendMessage("교환 취소");b.sendMessage("교환 취소");}
        }
    }
    @Override public boolean onCommand(CommandSender sender,Command cmd,String label,String[] args){
        if(!(sender instanceof Player p))return true;
        UUID id=p.getUniqueId();
        switch(cmd.getName()){
            case "shoplink"->{
                if(args.length!=1){p.sendMessage("/shoplink <웹에서 발급한 코드>");return true;}
                JsonObject b=request("link",p);b.addProperty("code",args[0]);send(p,b,r->p.sendMessage(str(r,"message")));
            }
            case "exchange"->{
                if(trades.containsKey(id)){open(p,"exchange","");return true;}
                Player other=args.length==1?Bukkit.getPlayerExact(args[0]):null;
                if(other==null||other.equals(p)||trades.containsKey(other.getUniqueId())){p.sendMessage("/거래 <접속한 다른 플레이어>");return true;}
                UUID target=other.getUniqueId();
                if(target.equals(invites.get(id))){
                    invites.remove(id);invites.remove(target);new Trade(other,p);
                }else{
                    invites.put(target,id);
                    other.sendMessage("거래 요청 · 수락하려면 /거래 "+p.getName());
                    p.sendMessage("거래를 신청했습니다.");
                    Bukkit.getScheduler().runTaskLater(this,()->invites.remove(target,id),1200);
                }
            }
            case "locker"->{
                if(args.length==0||!args[0].equals("보관")){open(p,"locker","");return true;}
                ItemStack hand=p.getInventory().getItemInMainHand();
                String asset=hand.hasItemMeta()?hand.getItemMeta().getPersistentDataContainer().get(key,PersistentDataType.STRING):null;
                if(asset==null||hand.getAmount()!=1){p.sendMessage("수령한 상점 아이템을 손에 들어주세요.");return true;}
                JsonObject data=request("return",p);data.addProperty("id",asset);
                data.addProperty("mc",hand.getType().name());
                data.addProperty("backup",Base64.getEncoder().encodeToString(hand.serializeAsBytes()));
                if(queue(data))p.getInventory().setItemInMainHand(null);
            }
            default->open(p,cmd.getName(),"");
        }
        return true;
    }
    private boolean queue(JsonObject o){
        Path path=queue.resolve(str(o,"requestId")+".json");
        try{
            Path temp=Files.createTempFile(queue,"pending",".tmp");
            Files.writeString(temp,o.toString());Files.move(temp,path,StandardCopyOption.ATOMIC_MOVE);
        }catch(Exception ex){getLogger().severe(ex.toString());return false;}
        retry(path);return true;
    }
    private void retry(Path path){
        if(!sending.add(path))return;
        try{
            JsonObject data=JsonParser.parseString(Files.readString(path)).getAsJsonObject();
            data.remove("backup");
            call(null,data,r->{
                try{Files.deleteIfExists(path);}catch(Exception ex){getLogger().warning(ex.toString());}
                sending.remove(path);
                Player player=Bukkit.getPlayer(UUID.fromString(str(data,"player")));
                if(player!=null)player.sendMessage(str(r,"message"));
            },()->sending.remove(path));
        }catch(Exception ex){sending.remove(path);getLogger().warning(ex.toString());}
    }
    @EventHandler(priority=EventPriority.HIGHEST,ignoreCancelled=true)
    public void death(PlayerDeathEvent e){
        Player p=e.getEntity();
        if(!linked.contains(p.getUniqueId()))return;
        JsonArray items=new JsonArray(),backup=new JsonArray();
        for(ItemStack stack:p.getInventory().getContents()){
            if(stack==null||stack.getType().isAir())continue;
            JsonObject row=new JsonObject();row.addProperty("mc",stack.getType().name());row.addProperty("count",stack.getAmount());
            String id=stack.getItemMeta().getPersistentDataContainer().get(key,PersistentDataType.STRING);
            if(id!=null)row.addProperty("id",id);
            items.add(row);backup.add(Base64.getEncoder().encodeToString(stack.serializeAsBytes()));
        }
        if(items.size()==0)return;
        JsonObject data=request("death",p);data.add("items",items);data.add("backup",backup);
        if(queue(data)){e.setKeepInventory(false);e.getDrops().clear();e.getItemsToKeep().clear();}
    }
}
