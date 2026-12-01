"""FIX party metadata must not alter the economic quote or its recipient."""
def test_valid_fix_party_metadata_preserves_business_quote_and_private_projection(tmp_path):
    import asyncio
    from collector.qtrade_fix import Framer, Session, encode
    from server.qt_quotes import QtQuoteBook

    book=QtQuoteBook(tmp_path/'qt.db',source_id='test',account_owners={'acct':'operator'})
    session=Session({'heartbeat_seconds':30},receive=book.ingest_fix,update=lambda **kwargs:None)
    fields=[('35','S'),('10176','4'),('537','3'),('18004','acct'),('18033','neg'),
            ('60','20261201-10:00:00'),('18045','N'),('48','000001'),('55','Synthetic'),
            ('100','XCFE'),('18035','1'),('54','1'),('132','2.12'),('18042','1')]
    for tail in ([],[('453','1'),('448','participant'),('447','D'),('452','1')]):
        message,=Framer().feed(encode(fields+tail))
        asyncio.run(session.process(message,probe=False))
    assert len(book.rows('operator'))==1
    assert book.rows('unrelated')==[]
    with book.db() as db:
        assert db.execute('SELECT COUNT(*) FROM qt_event').fetchone()[0]==1
