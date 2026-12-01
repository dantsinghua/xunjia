"""Managed live quote session. Uses the existing wire decoder and database writer."""
from __future__ import annotations
import asyncio
import time
from contextlib import suppress
from collector import qb_ws,qb_apollo
from collector.qb_gateway import WS, QuoteAuthenticationError, authenticate, merge_sid, validated_token
from collector.qb_ws import QuoteProtocolError, checked_packet, market_connect, quote_message, subscription_packet
from collector.store import Store
from server.quote_io import run_quote_io

# Rows are committed in arrival order, at most this many or this late per transaction.
FLUSH_ROWS = 200
FLUSH_SECONDS = 0.1

async def _join_io(call,*args):
    # Finish an already-issued database write before closing its connection.
    return await run_quote_io(call, *args)
class _Batch:
    """Bounded live-row buffer; INSERT IGNORE keeps replays idempotent."""
    def __init__(self,store,stats,update,dictionary):
        self.store,self.stats,self.update,self.dictionary=store,stats,update,dictionary
        self.rows=[];self.since=None
    def add(self,kind,row):
        if self.since is None:self.since=time.monotonic()
        self.rows.append((kind,row))
    async def flush(self):
        rows,self.rows,self.since=self.rows,[],None
        quotes=[row for kind,row in rows if kind==1];trades=[row for kind,row in rows if kind!=1]
        if quotes:
            self.stats['quotes_written']+=await _join_io(self.store.save,qb_apollo.BEST_QUOTES,quotes)
            self.stats['last_quote_at']=time.time()
        if trades:
            self.stats['trades_written']+=await _join_io(self.store.save,qb_apollo.TRADES,trades)
        worker=self.dictionary()
        if worker is not None:
            for _,row in rows:worker.enqueue(row.get('bond_uni_code'))
        self.update(state='streaming',**self.stats)
async def collect(values,update,database,*,dictionary_resolver=None):
    cookie=merge_sid(values['cookie'],values['sid'])
    if dictionary_resolver is None:
        from collector.bond_dictionary import resolver_from_env
        dictionary_resolver=resolver_from_env(cookie,values['device_id'])
    tok=await _join_io(authenticate,cookie,values['device_id'])
    token,deadline=validated_token(tok)
    holder=[]
    def open_store():
        import pymysql
        store=Store(False)
        store.conn=pymysql.connect(**database)
        holder.append(store)
        return store
    stats={'quotes_received':0,'quotes_written':0,'trades_written':0,'decode_errors':0,'last_quote_at':None,'last_frame_at':None}
    heartbeat=None;dictionary_worker=None;snapshot_task=None;batch=None
    try:
        store=await _join_io(open_store)
        batch=_Batch(store,stats,update,lambda:dictionary_worker)
        if dictionary_resolver is not None:
            from collector.bond_dictionary import DictionaryWorker
            dictionary_worker=DictionaryWorker(dictionary_resolver,store,update=update)
            dictionary_worker.start()
        async with market_connect(qb_ws.ws_url(WS,token),cookie,token,15) as ws:
            await ws.send(subscription_packet())
            update(state='subscribing',**stats)
            received_data=False
            async def load_day_snapshots():
                from collector.market_snapshot import fetch_snapshot
                for kind,path in (('quotes',qb_apollo.BEST_QUOTES),('trades',qb_apollo.TRADES)):
                    for attempt in range(2):
                        try:
                            rows=await _join_io(fetch_snapshot,kind,cookie,values['device_id'])
                            written=await _join_io(store.save,path,rows)
                            stats['quotes_written' if kind=='quotes' else 'trades_written']+=written
                            if dictionary_worker is not None:
                                for row in rows:dictionary_worker.enqueue(row.get('bond_uni_code'))
                            update(**stats,**{'snapshot_'+kind:'ready'})
                            break
                        except asyncio.CancelledError:raise
                        except Exception:
                            if attempt==0:await asyncio.sleep(2)
                            else:update(**{'snapshot_'+kind:'unavailable'})
            snapshot_task=asyncio.create_task(load_day_snapshots())
            async def beat():
                while True:
                    await asyncio.sleep(qb_ws.HEARTBEAT_SECONDS)
                    await ws.send(qb_ws.encode_packet(qb_ws.PT_PING))
            heartbeat=asyncio.create_task(beat())
            last_frame=time.monotonic();stall=qb_ws.HEARTBEAT_SECONDS*qb_ws.STALL_HEARTBEATS
            while deadline is None or time.time()<deadline:
                if heartbeat.done():heartbeat.result()
                now=time.monotonic()
                wait=(min(5,max(0,last_frame+stall-now)) if batch.since is None
                      else max(0,batch.since+FLUSH_SECONDS-now))
                try:raw=await asyncio.wait_for(ws.recv(),timeout=wait)
                except asyncio.TimeoutError:
                    if batch.rows:
                        await batch.flush()
                    elif time.monotonic()-last_frame>=stall:
                        # PINGs were sent but nothing (not even PONG) came back.
                        raise QuoteProtocolError('QUOTE_STREAM_STALLED')
                    continue
                last_frame=time.monotonic()
                stats['last_frame_at']=time.time()
                if isinstance(raw,str):continue
                try:
                    packet=checked_packet(raw)
                    if packet['type']==qb_ws.PT_ACK and packet['ackId']==1:
                        if not received_data:update(state='subscribed',**stats)
                        continue
                    message=quote_message(packet)
                    if message is None:continue
                    kind,row=message
                except (ValueError,TypeError,IndexError,KeyError,OverflowError):
                    stats['decode_errors']+=1;update(**stats);continue
                if kind==1:stats['quotes_received']+=1
                batch.add(kind,row)
                received_data=True
                if len(batch.rows)>=FLUSH_ROWS or time.monotonic()-batch.since>=FLUSH_SECONDS:
                    await batch.flush()
            raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    finally:
        if batch is not None and batch.rows:
            # Rows already received are committed before the connection closes.
            with suppress(Exception):
                await batch.flush()
        for task in (snapshot_task, heartbeat):
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        if dictionary_worker is not None:await dictionary_worker.close()
        for store in holder:
            def close():
                with store._lock:
                    if store.conn:store.conn.close();store.conn=None
            await _join_io(close)
