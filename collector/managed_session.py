"""Managed live quote session. Uses the existing wire decoder and database writer."""
from __future__ import annotations
import asyncio
import time
from contextlib import suppress
from collector import qb_ws,qb_apollo
from collector.qb_gateway import WS,authenticate,merge_sid,QuoteAuthenticationError
from collector.store import Store
from server.quote_probe import market_connect, validated_token, subscription_packet, checked_packet, quote_message
async def _join_io(call,*args):
    task=asyncio.create_task(asyncio.to_thread(call,*args))
    try:return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Finish an already-issued database write before closing its connection.
        while not task.done():
            try:await asyncio.shield(task)
            except asyncio.CancelledError:continue
            except Exception:break
        with suppress(Exception,asyncio.CancelledError):task.result()
        raise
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
    heartbeat=None;dictionary_worker=None;snapshot_task=None
    try:
        store=await _join_io(open_store)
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
                    await asyncio.sleep(20)
                    await ws.send(qb_ws.encode_packet(qb_ws.PT_PING))
            heartbeat=asyncio.create_task(beat())
            while deadline is None or time.time()<deadline:
                if heartbeat.done():heartbeat.result()
                try:raw=await asyncio.wait_for(ws.recv(),timeout=5)
                except asyncio.TimeoutError:continue
                stats['last_frame_at']=time.time()
                if isinstance(raw,str):continue
                try:
                    packet=checked_packet(raw)
                    if packet['type']==5 and packet['ackId']==1:
                        if not received_data:update(state='subscribed',**stats)
                        continue
                    message=quote_message(packet)
                    if message is None:continue
                    kind,row=message
                except (ValueError,TypeError,IndexError,KeyError,OverflowError):
                    stats['decode_errors']+=1;update(**stats);continue
                if kind==1:stats['quotes_received']+=1
                written=await _join_io(store.save,qb_apollo.BEST_QUOTES if kind==1 else qb_apollo.TRADES,[row])
                if dictionary_worker is not None:dictionary_worker.enqueue(row.get('bond_uni_code'))
                if kind==1:
                    stats['quotes_written']+=written
                    stats['last_quote_at']=time.time()
                else:stats['trades_written']+=written
                received_data=True
                update(state='streaming',**stats)
            raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    finally:
        if snapshot_task:
            snapshot_task.cancel()
            with suppress(asyncio.CancelledError,Exception):await snapshot_task
        if heartbeat:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError,Exception):await heartbeat
        if dictionary_worker is not None:await dictionary_worker.close()
        for store in holder:
            def close():
                with store._lock:
                    if store.conn:store.conn.close();store.conn=None
            await _join_io(close)
