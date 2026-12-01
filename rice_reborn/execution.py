"""Durable orders and fill accounting shared by REAL and PAPER."""
import hashlib,json,threading,time,uuid
from .models import dec,ZERO,new_position,wire
from .exchange import ExchangeError

FINAL={'FILLED','CANCELED','REJECTED','EXPIRED','EXPIRED_IN_MATCH','CANCELLED'}
ACTIVE={'PENDING','SENDING','NEW','PARTIALLY_FILLED','UNKNOWN','CANCEL_PENDING','ACCOUNTING_PENDING','WAITING_BALANCE','PAUSED'}
EDITABLE={'PENDING','NEW','PARTIALLY_FILLED','WAITING_BALANCE','PAUSED'}
UNRESOLVED=ACTIVE-EDITABLE

class TradeConflict(RuntimeError):
    """The order changed or is awaiting a definitive broker state."""

def order_id(mode,token):
    return hashlib.sha256((mode+':'+token).encode()).hexdigest()[:28]

class Execution:
    def __init__(self,store,gateway,strategy,notify=lambda *a,**k:None,clock=time.time):
        self.store=store; self.gateway=gateway; self.strategy=strategy; self.notify=notify; self.lock=threading.RLock(); self.clock=clock
        self.instruments={}; self.quotes={}; self.account={}; self.account_at=0; self.external_orders=[]; self.orders_at=0; self.settings={}; self.bot={'REAL':False,'PAPER':False}
        for order in store.all('order'):
            if order['status']=='SENDING': order['status']='UNKNOWN'; store.put('order',order['id'],order)
            elif order['source']=='BOT' and order['status']=='PENDING': order['status']='CANCELED'; store.put('order',order['id'],order)
    def save_order(self,order):
        # Keep UI/manual history aligned with the committed state transition.
        with self.store.transaction():
            previous=self.store.get('order',order['id'])
            self.store.put('order',order['id'],order)
            fields=('status','filled','result','broker_id')
            if previous and any(previous.get(k)!=order.get(k) for k in fields):
                signature=hashlib.sha256(json.dumps(wire({k:order.get(k) for k in fields}),sort_keys=True).encode()).hexdigest()[:24]
                self.store.event('order-state:'+order['id']+':'+signature,'ORDER',order,order['mode'],order['symbol'],self.clock())
    def positions(self,mode=None): return [p for p in self.store.all('position') if dec(p['quantity'])>0 and (not mode or p['mode']==mode)]
    def orders(self,mode=None): return [o for o in self.store.all('order') if not mode or o['mode']==mode]
    def quote(self,name):
        q=self.quotes.get(name,{})
        if not -5<=self.clock()-q.get('at',0)<=10 or dec(q.get('price',0))<=0: raise ValueError('Chờ giá thị trường mới (tối đa 10 giây).')
        return dec(q['price'])
    def guard_real_trade(self):
        self.gateway.guard_trade()
        if not self.account_at or not 0<=self.clock()-self.account_at<=20: raise ValueError('Snapshot tài khoản cũ; chờ đồng bộ.')
        if self.account.get('canTrade') is not True: raise PermissionError('Tài khoản Binance chưa xác nhận có quyền giao dịch.')
    def balance(self,mode,asset='USDT'):
        if mode=='PAPER':
            if asset=='USDT': return dec(self.store.get('paper','cash',self.settings.get('paper_capital','1000')))
            return sum((dec(p['quantity']) for p in self.positions(mode) if p['symbol']==asset+'USDT'),ZERO)
        if self.clock()-self.account_at>20: raise ValueError('Snapshot tài khoản cũ; chờ đồng bộ.')
        return next((dec(x['free']) for x in self.account.get('balances',[]) if x['asset']==asset),ZERO)
    def reserved(self,mode,side,name=None):
        # Broker working orders are already excluded from Binance free balances.
        return sum((dec(o['remaining'])*(dec(o['reserve_price']) if side=='BUY' else 1) for o in self.orders(mode)
            if o['side']==side and o['status'] in ACTIVE and (not name or o['symbol']==name)
            and (mode=='PAPER' or not o.get('broker_id'))),ZERO)
    def available(self,mode,asset='USDT',release=ZERO):
        return max(ZERO,self.balance(mode,asset)+release-self.reserved(mode,'BUY' if asset=='USDT' else 'SELL',None if asset=='USDT' else asset+'USDT'))
    def create(self,data,source='MANUAL',decision=None,parent_trade=None):
        with self.lock:
            mode=data.get('mode'); side=data.get('side'); name=data['symbol']; kind=data.get('type','MARKET')
            if mode not in ('REAL','PAPER') or side not in ('BUY','SELL') or kind not in ('MARKET','LIMIT','LOCAL_LIMIT'): raise ValueError('Sổ/chiều/loại lệnh không hợp lệ.')
            entry_plan=data.get('entry_plan',{})
            if not isinstance(entry_plan,dict) or set(entry_plan)-{'protect_enabled','e_enabled','take_profit_pct','initial_sl_pct'}:
                raise ValueError('Cấu hình lượt mua không hợp lệ.')
            if entry_plan and (side!='BUY' or source!='MANUAL'): raise ValueError('Cấu hình riêng chỉ dùng cho lượt mua tay.')
            for key,value in entry_plan.items():
                if key.endswith('_enabled'):
                    if type(value) is not bool: raise ValueError('E/M phải là boolean.')
                elif not (dec('-99.99')<=dec(value)<=0 if key=='initial_sl_pct' else 0<=dec(value)<=10000):
                    raise ValueError('SL/TP riêng ngoài giới hạn.')
            token=str(data.get('request_id') or uuid.uuid4().hex)
            if len(token)>100: raise ValueError('Request ID quá dài.')
            oid=order_id(mode,token)
            signature=hashlib.sha256(json.dumps(wire({k:v for k,v in data.items() if k!='request_id'}),sort_keys=True).encode()).hexdigest()
            existing=self.store.get('order',oid)
            if existing:
                if existing['signature']!=signature: raise ValueError('Request ID đã dùng cho nội dung khác.')
                return existing
            if mode=='REAL': self.guard_real_trade()
            instrument=self.instruments.get(name)
            if not instrument: raise ValueError('Cặp Spot USDT không được hỗ trợ.')
            current=self.quote(name); price=dec(data.get('price') or current); qty=dec(data['quantity'])
            instrument.validate(qty,current if kind=='MARKET' else price,kind=='MARKET')
            p=None
            if side=='SELL':
                p=self.store.get('position',data.get('trade_id',''))
                if not p or p['mode']!=mode or p['symbol']!=name: raise ValueError('Phải chọn đúng vị thế/sổ để bán.')
                allocated=sum((dec(o['remaining']) for o in self.orders(mode) if o.get('trade_id')==p['id'] and o['side']=='SELL' and o['status'] in ACTIVE),ZERO)
                if qty>dec(p['quantity'])-allocated: raise ValueError('Khối lượng vượt phần vị thế chưa dành cho SELL.')
                if qty>self.available(mode,instrument.base): raise ValueError('Coin khả dụng không đủ (có thể đang khóa ở lệnh khác).')
            reserve=(current if kind=='MARKET' else price)*dec('1.002')
            if side=='BUY' and qty*reserve>self.available(mode): raise ValueError('USDT khả dụng không đủ gồm dự phòng phí.')
            if source=='BOT':
                if not self.bot[mode]: raise ValueError('BOT đang OFF.')
                if side=='SELL' and (not p['managed'] or not p.get('auto_sell',True) or not p.get('bot_trade',True)): raise ValueError('Vị thế chưa bật quản lý/BOT/tự bán.')
                priority=self.settings.get('priority',{}).get(name,{})
                if priority.get('mode')=='ALERT': raise ValueError('Mã Priority ALERT chỉ nhận tín hiệu.')
                if mode=='REAL':
                    owned={o['broker_id'] for o in self.orders(mode) if o['symbol']==name and o.get('broker_id')}
                    if side=='BUY' and any(x['symbol']==name and str(x['orderId']) not in owned for x in self.external_orders): raise ValueError('Có lệnh ngoài app đang hoạt động cùng cặp.')
                    physical=sum((dec(x['free'])+dec(x['locked']) for x in self.account.get('balances',[]) if x['asset']==instrument.base),ZERO)
                    recorded=sum((dec(p['quantity']) for p in self.positions(mode) if p['symbol']==name),ZERO)
                    if recorded>physical: raise ValueError('CHỜ ĐỐI SOÁT: số dư Binance thấp hơn sổ vị thế.')
            now=self.clock()
            order={'id':oid,'signature':signature,'client_id':'RR'+oid,'symbol':name,'mode':mode,'side':side,'type':'LIMIT' if kind in ('LIMIT','LOCAL_LIMIT') else 'MARKET',
                'local_trigger':kind=='LOCAL_LIMIT','price':str(price),'reserve_price':str(reserve),'quantity':str(qty),'remaining':str(qty),'filled':'0','notional':'0',
                'status':'PENDING','source':source,'reason':data.get('reason','MANUAL'),'trade_id':p['id'] if p else parent_trade or uuid.uuid4().hex,
                'created_at':now,'updated_at':now,'broker_id':'','cross_id':(decision or {}).get('cross',{}).get('id','') if (decision or {}).get('cross') else '',
                'decision':decision or {},'exit':data.get('exit'),'entry_plan':entry_plan, 'result':'CHƯA GỬI SÀN'}
            with self.store.transaction():
                self.save_order(order); self.store.event('order:'+oid,'ORDER',order,mode,name,now)
                if source=='BOT' and side=='BUY' and order['cross_id']:
                    m=self.strategy.memory(name,mode,now); m['attempted'].append(order['cross_id']); self.strategy.save(name,mode,m)
            self.notify('order:'+oid,'orders',name,f'{mode} {side} {qty} · CHỜ GỬI · {order["reason"]}')
            return order
    def cancel(self,oid):
        with self.lock:
            order=self.store.get('order',oid)
            if not order: raise ValueError('Không tìm thấy lệnh.')
            if order['status'] in FINAL: return order
            if not self.editable(order): raise TradeConflict('Lệnh chưa rõ; cần đối soát trước khi hủy/sửa.')
            if order['mode']=='REAL': self.gateway.guard_trade()
            if order['mode']=='REAL' and order.get('broker_id'):
                order['status']='CANCEL_PENDING'; self.save_order(order)
                try: self.report(order,self.gateway.cancel(order))
                except ExchangeError as exc:
                    order['result']=str(exc); self.save_order(order); raise
                except (ValueError,KeyError,TypeError) as exc:
                    raise TradeConflict('Chưa xác nhận hủy lệnh gốc; chờ đối soát.') from exc
            else:
                order.update(status='CANCELED',result='Đã hủy tại local',updated_at=self.clock()); self.save_order(order)
            return self.store.get('order',oid)

    def editable(self,order):
        if order['status'] not in EDITABLE: return False
        return order['mode']!='REAL' or order['status'] not in ('NEW','PARTIALLY_FILLED') or bool(order.get('broker_id'))

    def preflight_replace(self,old,quantity,price):
        mode,name=old['mode'],old['symbol']
        if mode=='REAL': self.guard_real_trade()
        instrument=self.instruments.get(name)
        if not instrument: raise ValueError('Cặp Spot USDT không được hỗ trợ.')
        self.quote(name)
        instrument.validate(quantity,price)
        remaining=dec(old['remaining'])
        if quantity>remaining: raise TradeConflict('Lệnh thay vượt khối lượng còn lại; tải lại lệnh.')
        is_buy=old['side']=='BUY'
        asset='USDT' if is_buy else instrument.base
        release=remaining*dec(old['reserve_price']) if is_buy else remaining
        if mode=='REAL' and old.get('broker_id'):
            locked=next((dec(b['locked']) for b in self.account.get('balances',[]) if b['asset']==asset),ZERO)
            release=min(remaining*dec(old['price']) if is_buy else remaining,locked)
        if not is_buy:
            position=self.store.get('position',old['trade_id'])
            allocated=sum((dec(o['remaining']) for o in self.orders(mode) if o.get('trade_id')==old['trade_id'] and o['side']=='SELL' and o['status'] in ACTIVE and o['id']!=old['id']),ZERO)
            if not position or quantity>dec(position['quantity'])-allocated:
                raise TradeConflict('Vị thế chưa đủ khối lượng khả dụng cho lệnh thay.')
        required=quantity*price*dec('1.002') if is_buy else quantity
        if required>self.available(mode,asset,release): raise ValueError('Số dư khả dụng không đủ cho lệnh thay.')

    def replace(self,oid,data):
        with self.lock:
            old=self.store.get('order',oid)
            if not old or old['type']!='LIMIT': raise ValueError('Chỉ sửa lệnh LIMIT.')
            request_id=data.get('request_id')
            if not isinstance(request_id,str) or not request_id.strip() or len(request_id)>100:
                raise ValueError('Cần request_id hợp lệ để sửa lệnh.')
            intent=self.store.get('amendment',oid)
            if intent and request_id!=intent['request_id']:
                # An amended request can be replaced only after the original is confirmed open with new fills.
                if not self.editable(old) or dec(old['filled'])==dec(intent['filled']) or 'expected_filled' not in data:
                    raise TradeConflict('Lệnh đã có yêu cầu sửa khác; kiểm tra lại trạng thái.')
                intent=None
            baseline=dec(data.get('expected_filled',intent['filled'] if intent else old['filled']))
            quantity=dec(data.get('quantity',intent['quantity'] if intent else old['remaining']))
            price=dec(data.get('price',intent['price'] if intent else old['price']))
            token='replace:'+hashlib.sha256((oid+':'+request_id).encode()).hexdigest()
            if intent:
                if (baseline,quantity,price)!=tuple(dec(intent[k]) for k in ('filled','quantity','price')):
                    raise TradeConflict('Lệnh đã có yêu cầu sửa khác; kiểm tra lại trạng thái.')
                existing=self.store.get('order',order_id(old['mode'],token))
                if existing: return existing
            if baseline!=dec(old['filled']) or old['status']=='FILLED' or dec(old['remaining'])<=0:
                raise TradeConflict('Khối lượng đã khớp thay đổi; tải lại và kiểm tra lệnh.')
            if self.editable(old):
                self.preflight_replace(old,quantity,price)
                if not intent:
                    self.store.put('amendment',oid,{'request_id':request_id,'filled':baseline,'quantity':quantity,'price':price})
                try: old=self.cancel(oid)
                except ExchangeError as exc:
                    raise TradeConflict('Chưa xác nhận hủy lệnh gốc; chờ đối soát rồi thử lại cùng yêu cầu.') from exc
            elif not intent:
                raise TradeConflict('Lệnh gốc đã kết thúc hoặc đang đối soát; tải lại trạng thái.')
            if old['status'] not in ('CANCELED','CANCELLED') or baseline!=dec(old['filled']):
                raise TradeConflict('Lệnh gốc chưa hủy hoặc khối lượng khớp đã đổi; chưa tạo lệnh thay.')
            if old['mode']=='REAL':
                try: self.account=self.gateway.account(); self.account_at=self.clock()
                except ExchangeError as exc:
                    raise TradeConflict('Lệnh gốc đã hủy; chờ đồng bộ số dư rồi thử lại cùng yêu cầu.') from exc
            # The journal precedes cancellation. A committed replacement is recovered by its deterministic ID.
            try:
                kind='LOCAL_LIMIT' if old.get('local_trigger') and not old.get('broker_id') else 'LIMIT'
                return self.create({'mode':old['mode'],'side':old['side'],'symbol':old['symbol'],'type':kind,
                    'quantity':wire(quantity),'price':wire(price),'trade_id':old['trade_id'],'request_id':token,'reason':'REPLACE:'+oid,
                    'entry_plan':old.get('entry_plan',{})},parent_trade=old['trade_id'])
            except (ValueError,PermissionError,ExchangeError) as exc:
                raise TradeConflict('Lệnh gốc đã hủy; chưa tạo lệnh thay. '+str(exc)) from exc

    def process(self,exit_decisions=None,*,symbol=None):
        exit_decisions=exit_decisions or {}
        with self.lock:
            for order in self.orders():
                if symbol is not None and order['symbol']!=symbol: continue
                if order['status'] not in ('PENDING','NEW','PARTIALLY_FILLED','WAITING_BALANCE'): continue
                mode=order['mode']
                if order['source']=='BOT' and not self.bot[mode] and not order.get('broker_id'):
                    order.update(status='CANCELED',result='BOT OFF'); self.save_order(order); continue
                try:
                    price=self.quote(order['symbol'])
                    if order['side']=='BUY' and not order.get('broker_id'):
                        own=dec(order['remaining'])*dec(order['reserve_price'])
                        bounded_price=price if order['type']=='MARKET' else dec(order['price'])
                        if dec(order['remaining'])*bounded_price*dec('1.002')>self.available(mode)+own:
                            order.update(status='REJECTED',result='Sức mua thay đổi trước gửi/khớp'); self.save_order(order); continue
                    if order['source']=='BOT' and order['side']=='SELL' and not order.get('broker_id'):
                        p=self.store.get('position',order['trade_id']); current=exit_decisions.get(order['trade_id']); original=order.get('exit') or {}
                        if not p or not p['managed'] or not p.get('auto_sell',True) or not p.get('bot_trade',True) or not current or current['occurrence']!=original.get('occurrence') or current['policy']!='AUTO':
                            order.update(status='CANCELED',result='RECHECK: điều kiện/quyền đã đổi'); self.save_order(order); continue
                    if order.get('local_trigger') and ((order['side']=='BUY' and price>dec(order['price'])) or (order['side']=='SELL' and price<dec(order['price']))): continue
                    if mode=='PAPER':
                        if order['type']=='LIMIT' and ((order['side']=='BUY' and price>dec(order['price'])) or (order['side']=='SELL' and price<dec(order['price']))): continue
                        fill_price=price*(dec('1.0005') if order['side']=='BUY' else dec('.9995'))
                        if order['type']=='LIMIT': fill_price=min(fill_price,dec(order['price'])) if order['side']=='BUY' else max(fill_price,dec(order['price']))
                        q=dec(order['remaining']); self.apply_fill(order,{'id':'paper:'+order['id'],'qty':str(q),'price':str(fill_price),'commission':str(q*fill_price*dec('.001')),'commissionAsset':'USDT','time':int(self.clock()*1000)})
                        order=self.store.get('order',order['id']); order.update(status='FILLED',result='PAPER khớp mô phỏng'); self.save_order(order)
                    elif not order.get('broker_id'):
                        self.guard_real_trade()
                        self.quote(order['symbol'])
                        order.update(status='SENDING',updated_at=self.clock()); self.save_order(order)
                        try: row=self.gateway.place(order)
                        except ExchangeError as exc:
                            order.update(status='UNKNOWN' if exc.unknown else 'REJECTED',result=str(exc)); self.save_order(order)
                        else:
                            try: self.report(order,row)
                            except (ValueError,KeyError,TypeError):
                                current=self.store.get('order',order['id'])
                                if current['status'] not in FINAL:
                                    current.update(status='ACCOUNTING_PENDING' if current.get('broker_id') else 'UNKNOWN',result='Phản hồi chưa xác minh; chờ đối soát.')
                                    self.save_order(current)
                except (ValueError,PermissionError) as exc:
                    if not order.get('broker_id'): order.update(status='PAUSED',result=str(exc)); self.save_order(order)

    def report(self,order,row,trades=None,*,lookup_fee=True):
        current=self.store.get('order',order['id'])
        broker_id=str(row['orderId']); known=current.get('broker_id')
        client_id=row.get('origClientOrderId',row.get('clientOrderId'))
        if row['symbol']!=current['symbol'] or not broker_id.isdigit() or (broker_id!=known if known else client_id!=current['client_id']):
            raise ValueError('Phản hồi không đúng lệnh.')
        executed=dec(row['executedQty']); status=row['status']
        if not dec(current['filled'])<=executed<=dec(current['quantity']) or (status=='FILLED' and executed!=dec(current['quantity'])):
            raise ValueError('Số lượng đã khớp trong phản hồi không hợp lệ.')
        current['broker_id']=broker_id
        if not known: self.save_order(current)
        fills=row.get('fills',[]) if trades is None else [x for x in trades if str(x.get('orderId'))==current['broker_id']]
        for f in fills:
            fid=f.get('tradeId',f.get('id'))
            if fid is None: continue
            fill={**f,'id':current['symbol']+':'+str(fid),'qty':f.get('qty',f.get('quantity')),'time':f.get('time',row.get('transactTime',int(time.time()*1000)))}
            self.apply_fill(current,fill,lookup_fee=lookup_fee)
        current=self.store.get('order',order['id'])
        if status=='PENDING_CANCEL': status='CANCEL_PENDING'
        if status not in ACTIVE|FINAL: status='UNKNOWN'
        if executed!=dec(current['filled']): status='ACCOUNTING_PENDING'
        current.update(status=status,result='CHỜ ĐỐI SOÁT KHỚP' if status=='ACCOUNTING_PENDING' else status,updated_at=self.clock())
        self.save_order(current)
        return status

    def reconcile(self):
        ready=True
        for order in self.orders('REAL'):
            broker_id=order.get('broker_id')
            if order['status'] not in ACTIVE or (not broker_id and order['status'] in ('PENDING','WAITING_BALANCE','PAUSED')): continue
            try:
                row=self.gateway.order(order['symbol'],order['client_id'],**({'broker_id':broker_id} if broker_id else {}))
                trades=self.gateway.trades(order['symbol'],order_id=row['orderId']) if dec(row['executedQty'])>dec(order['filled']) else []
                with self.lock:
                    if self.store.get('order',order['id'])!=order:
                        ready=False
                        continue
                    if self.report(order,row,trades,lookup_fee=False) in UNRESOLVED: ready=False
            except (ExchangeError,ValueError,KeyError,TypeError) as exc:
                ready=False
                with self.lock:
                    # A failed or stale lookup cannot invalidate a concurrent cancellation.
                    if self.store.get('order',order['id'])==order:
                        order['result']=str(exc); self.save_order(order)
        self.repair_fees()
        return ready
    def repair_fees(self):
        from .accounting import rebuild
        pending=[p for p in self.store.all('position') if p.get('fees_pending')]
        for p in pending[:5]:
            with self.store.transaction() as db:
                rows=[{**dict(x),'payload':json.loads(x['payload'])} for x in db.execute('SELECT * FROM events WHERE kind="FILL" AND json_extract(payload,"$.trade_id")=? ORDER BY at,seq',(p['id'],))]
            changed=False
            for row in rows:
                f=row['payload']; asset=f.get('commissionAsset','USDT')
                if f.get('fee_usdt') is not None or dec(f.get('commission',0))==0: continue
                try:
                    minute=int(row['at']*1000)//60000*60000; bars=self.gateway.klines(asset+'USDT','1m',1,minute,minute+59999)
                    if not bars or bars[0]['open_time']!=minute or not bars[0]['closed']: continue
                    f.update(fee_usdt=str(dec(f['commission'])*dec(bars[0]['close'])),fee_valuation='ESTIMATED_MINUTE_CLOSE'); changed=True
                except ExchangeError: continue
            if not changed: continue
            with self.lock,self.store.transaction() as db:
                current=self.store.get('position',p['id'])
                # Fills may have arrived while the public price was being read.
                latest=[{**dict(x),'payload':json.loads(x['payload'])} for x in db.execute('SELECT * FROM events WHERE kind="FILL" AND json_extract(payload,"$.trade_id")=? ORDER BY at,seq',(p['id'],))]
                repairs={x['id']:x['payload'] for x in rows}
                for row in latest:
                    if row['id'] in repairs: row['payload']=repairs[row['id']]
                seeded=current.get('source')=='ADOPTED'
                result=rebuild(latest,self.instruments[p['symbol']].base,current['original'] if seeded else 0,current['entry'] if seeded else 0)
                if result.pop('quantity')!=dec(current['quantity']): continue
                sale_values=result.pop('sells'); current.update(result,fees_estimated=True)
                for row in latest:
                    f=row['payload']
                    if row['id'] in sale_values: f.update(sale_values[row['id']])
                    db.execute('UPDATE events SET payload=? WHERE id=?',(json.dumps(wire(f),ensure_ascii=False),row['id']))
                self.store.put('position',p['id'],current)
                self.store.event('fees-repaired:'+p['id']+':'+str(len(latest)),'FEE_ADJUSTMENT',{'trade_id':p['id'],'source':'ESTIMATED_MINUTE_CLOSE'},p['mode'],p['symbol'])
                if not current['fees_pending'] and dec(current['quantity'])==0:
                    memory=self.strategy.memory(p['symbol'],p['mode'],self.clock()); reset=memory.get('loss_reset_at',0)
                    closed=sorted([x for x in self.store.all('position') if x['symbol']==p['symbol'] and x['mode']==p['mode'] and x.get('closed_at',0)>reset],key=lambda x:x['closed_at'],reverse=True)
                    streak=0; unresolved=any(x.get('fees_pending') for x in closed)
                    for item in closed:
                        if item.get('fees_pending') or dec(item.get('realized_net',0))>=0: break
                        streak+=1
                    memory.update(loss_streak=streak,loss_accounting_pending=unresolved)
                    if streak>=self.settings['rules']['loss_lock_count']:
                        memory['loss_lock_until']=-1 if self.settings['rules']['loss_lock_mode']=='MANUAL' else closed[0]['closed_at']+self.settings['rules']['loss_lock_hours']*3600
                    self.strategy.save(p['symbol'],p['mode'],memory)
    def apply_fill(self,order,fill,*,lookup_fee=True):
        # Convert a non-quote commission before entering the financial transaction.
        # Historical minute close is an explicitly estimated valuation, never a new fill.
        asset=fill.get('commissionAsset','USDT'); fee=dec(fill.get('commission',0)); base=self.instruments[order['symbol']].base
        fee_quote=fee if asset=='USDT' else ZERO if asset==base or fee==0 else None
        at=float(fill.get('time',self.clock()*1000))/1000
        if fee_quote is None:
            q=self.quotes.get(asset+'USDT',{})
            if abs(q.get('at',0)-at)<=10 and dec(q.get('price',0))>0: fee_quote=fee*dec(q['price'])
            elif lookup_fee and order['mode']=='REAL' and self.gateway.configured:
                try:
                    minute=int(at*1000)//60000*60000; rows=self.gateway.klines(asset+'USDT','1m',1,minute,minute+59999)
                    if rows and rows[0]['open_time']==minute and rows[0]['closed']: fee_quote=fee*dec(rows[0]['close'])
                except ExchangeError: pass
        estimated=asset not in ('USDT',base) and fee_quote is not None
        fill={**fill,'fee_usdt':str(fee_quote) if fee_quote is not None else None,'fee_valuation':'ESTIMATED_MARKET_PRICE' if estimated else 'QUOTE_OR_BASE' if fee_quote is not None else 'UNKNOWN'}
        with self.store.transaction():
            receipt_key=order['mode']+':fill:'+str(fill['id'])
            if not self.store.receipt(receipt_key): return
            o=self.store.get('order',order['id']); q,p=dec(fill['qty']),dec(fill['price']); fee=dec(fill.get('commission',0)); asset=fill.get('commissionAsset','USDT'); base=self.instruments[o['symbol']].base
            if q<=0 or p<=0 or q>dec(o['remaining']): raise ValueError('Fill không hợp lệ hoặc vượt lượng còn lại.')
            at=float(fill.get('time',time.time()*1000))/1000
            first=dec(o['filled'])==0
            position=self.store.get('position',o['trade_id'])
            if o['side']=='BUY':
                if position is None:
                    m=self.strategy.memory(o['symbol'],o['mode'],at); r=self.settings['rules']
                    position=new_position(o['symbol'],0,p,o['mode'],id=o['trade_id'],managed=True,source=o['source'],opened_at=at,
                        sl_price=str(p*(1+dec(r['reentry_sl_pct'] if m.get('loss_streak',0)>0 else r['initial_sl_pct'])/100)))
                    plan=o.get('entry_plan',{})
                    for key in ('protect_enabled','e_enabled'):
                        if key in plan: position[key]=plan[key]
                    for key in ('take_profit_pct','initial_sl_pct'):
                        if key in plan: position['overrides'][key]=float(dec(plan[key]))
                    if 'initial_sl_pct' in plan:
                        position.update(sl_price='0',sl_enabled=dec(plan['initial_sl_pct'])<0)
                    if 'take_profit_pct' in plan: position['tp_enabled']=dec(plan['take_profit_pct'])>0
                old=dec(position['original']); net=q-(fee if asset==base else ZERO)
                position['entry']=str((dec(position['entry'])*old+p*net)/(old+net)); position['original']=str(old+net); position['quantity']=str(dec(position['quantity'])+net)
                position['remaining_cost_usdt']=str(dec(position.get('remaining_cost_usdt',dec(position['entry'])*old))+q*p+(fee_quote or ZERO))
                if fee_quote is None: position['fees_pending']=True
                if first and old==0: self.strategy.consume(o['symbol'],o['mode'],o['cross_id'],at)
            else:
                if not position: raise ValueError('Fill SELL thiếu vị thế liên kết.')
                reduction=q+(fee if asset==base else ZERO)
                if reduction>dec(position['quantity']): raise ValueError('SELL vượt sổ vị thế; cần đối soát.')
                gross=q*(p-dec(position['entry']))
                cost=dec(position.get('remaining_cost_usdt',dec(position['entry'])*dec(position['quantity'])))
                allocated=cost*reduction/dec(position['quantity'])
                net=q*p-allocated-(fee_quote or ZERO)
                position['remaining_cost_usdt']=str(cost-allocated)
                position['quantity']=str(dec(position['quantity'])-reduction); position['realized_gross']=str(dec(position.get('realized_gross',0))+gross)
                position['realized_net']=str(dec(position.get('realized_net',0))+net)
                if fee_quote is None: position['fees_pending']=True
                m=position.setdefault('metrics',{}); ex=o.get('exit') or {}; reason=ex.get('reason',o['reason'])
                if first:
                    if reason=='TP': m['tp_filled']=True
                    if reason=='E': m.setdefault('e',{})['filled']=int(ex['occurrence'].split(':')[-1])
                    if reason in ('ARM','DYNAMIC'):
                        track=m.setdefault(reason+':AUTO',{'count':0,'anchor':0,'peak':0}); track.update(count=track['count']+1,anchor=min(float(p),float(ex['price'])),peak=0)
                if dec(position['quantity'])==0:
                    position['closed_at']=at; self.strategy.consume(o['symbol'],o['mode'],'',at)
                    memory=self.strategy.memory(o['symbol'],o['mode'],at); pnl=dec(position.get('realized_net',0))
                    if position.get('fees_pending'): memory['loss_accounting_pending']=True
                    else:
                        memory['loss_streak']=memory.get('loss_streak',0)+1 if pnl<0 else 0
                        if memory['loss_streak']>=self.settings['rules']['loss_lock_count']:
                            memory['loss_lock_until']=-1 if self.settings['rules']['loss_lock_mode']=='MANUAL' else at+self.settings['rules']['loss_lock_hours']*3600
                    self.strategy.save(o['symbol'],o['mode'],memory)
                    capital_key=o['mode']+':'+o['symbol']; ledger=self.store.get('capital',capital_key)
                    if ledger and pnl<0 and not self.settings.get('priority',{}).get(o['symbol']):
                        ledger['ceiling']=str(max(ZERO,dec(ledger['ceiling'])+pnl)); self.store.put('capital',capital_key,ledger)
                if o['source']=='MANUAL': self.store.put('pause',o['mode'],at+self.settings['manual_sell_pause_minutes']*60)
                fill={**fill,'gross_pnl':str(gross),'net_pnl':str(net) if fee_quote is not None and not position.get('fees_pending') else None}
            if estimated: position['fees_estimated']=True
            position['fees'][asset]=str(dec(position['fees'].get(asset,0))+fee)
            o.update(filled=str(dec(o['filled'])+q),remaining=str(dec(o['remaining'])-q),notional=str(dec(o['notional'])+q*p),updated_at=time.time())
            if dec(o['remaining'])==0: o['status']='FILLED'
            if o['mode']=='PAPER':
                cash=self.balance('PAPER'); cash+=q*p-fee if o['side']=='SELL' else -(q*p+fee); self.store.put('paper','cash',str(cash))
            self.store.put('position',position['id'],position); self.save_order(o)
            self.store.event(receipt_key,'FILL',{**fill,'order_id':o['id'],'trade_id':o['trade_id'],'side':o['side'],'symbol':o['symbol']},o['mode'],o['symbol'],at)
        self.notify(receipt_key,'orders',o['symbol'],f'{o["mode"]} {o["side"]} KHỚP {q} @ {p} · {o["reason"]}')
