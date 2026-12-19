"""Qdrant-backed semantic index for clinical fact documents."""
import atexit
from uuid import NAMESPACE_URL, uuid5

from qdrant_client import QdrantClient, models

_clients = {}


class QdrantIndex:
    def __init__(self, settings):
        self.settings = settings
        # A URL is used for a standalone Qdrant service. The local path is an embedded
        # Qdrant instance used while the workstation service is being installed.
        key=('server',settings.qdrant_url) if settings.qdrant_url else ('embedded',str(settings.qdrant_path))
        if key not in _clients:
            try:
                _clients[key] = QdrantClient(url=settings.qdrant_url) if settings.qdrant_url else QdrantClient(path=str(settings.qdrant_path))
            except RuntimeError as exc:
                if not settings.qdrant_url and 'already accessed' in str(exc):
                    raise ValueError('本机 Qdrant 正被其他进程使用；请通过正在运行的页面构建，或先停止另一个服务再运行命令行构建。') from exc
                raise
            atexit.register(_clients[key].close)
        self.client = _clients[key]
        self.collection = settings.qdrant_collection

    def _ensure(self, dimension):
        if not self.client.collection_exists(self.collection):
            self.client.create_collection(self.collection, vectors_config=models.VectorParams(size=dimension, distance=models.Distance.COSINE))
            self.client.create_payload_index(self.collection, 'configuration', models.PayloadSchemaType.KEYWORD)
            self.client.create_payload_index(self.collection, 'case_id', models.PayloadSchemaType.KEYWORD)
            return
        info = self.client.get_collection(self.collection)
        actual = info.config.params.vectors.size
        if actual != dimension:
            raise ValueError(f'Qdrant 向量维度为 {actual}，当前嵌入模型返回 {dimension}；请使用新的集合名重建索引')

    def replace(self, docs, vectors, configuration):
        if not docs: return
        if len(docs) != len(vectors): raise ValueError('向量数量与事实文档数量不一致')
        self._ensure(len(vectors[0]))
        case_ids=sorted({doc['case_id'] for doc in docs})
        points=[]
        for doc, vector in zip(docs, vectors):
            point_id=str(uuid5(NAMESPACE_URL, f"{configuration}:{doc['fact_id']}:{doc['text']}"))
            points.append(models.PointStruct(id=point_id, vector=vector, payload={
                'configuration': configuration, 'case_id': doc['case_id'], 'fact_id': doc['fact_id'], 'concept': doc['concept'],
            }))
        written = self.client.upsert(self.collection, points, wait=True)
        if written.status != models.UpdateStatus.COMPLETED:
            raise RuntimeError('向量写入未确认完成，保留现有点位')

        # Keep the old points available until the replacement is confirmed.
        # Scope cleanup to the cases and configuration this build owns.
        obsolete = models.Filter(must=[
            models.FieldCondition(key='configuration', match=models.MatchValue(value=configuration)),
            models.FieldCondition(key='case_id', match=models.MatchAny(any=case_ids)),
        ], must_not=[models.HasIdCondition(has_id=[point.id for point in points])])
        removed = self.client.delete(self.collection, obsolete, wait=True)
        if removed.status != models.UpdateStatus.COMPLETED:
            raise RuntimeError('旧向量清理未确认完成')

    def search(self, vector, configuration, limit, active_fact_ids=None, *, audit=None):
        if audit is not None:
            audit.update(scope="not_scanned", excluded_points=[])
        if limit<=0:return []
        if not self.client.collection_exists(self.collection): return []
        if active_fact_ids is not None:active_fact_ids=set(active_fact_ids)
        conditions=[models.FieldCondition(key='configuration',match=models.MatchValue(value=configuration))]
        if active_fact_ids is not None:
            if not active_fact_ids:return []
            if self.settings.qdrant_url:
                conditions.append(models.FieldCondition(key='fact_id',match=models.MatchAny(any=sorted(active_fact_ids))))
        self._ensure(len(vector))
        # Local Qdrant evaluates MatchAny with a linear scan for every point.
        # Keep cosine ranking in Qdrant, then filter with a set. Expand the ranked
        # prefix until enough active points exist, so stale points cannot hide hits.
        fetch_limit=limit
        while True:
            points=self.client.query_points(self.collection, query=vector,
                query_filter=models.Filter(must=conditions),limit=fetch_limit,with_payload=True).points
            if self.settings.qdrant_url or active_fact_ids is None:
                if audit is not None:
                    audit['scope']='server_prefilter' if self.settings.qdrant_url else 'configuration_only'
                return points
            active=[p for p in points if (p.payload or {}).get('fact_id') in active_fact_ids]
            if len(active)>=limit or len(points)<fetch_limit:
                if audit is not None:
                    audit['scope']='local_ranked_prefix'
                    audit['examined_points']=len(points)
                    audit['excluded_points']=[
                        {'point_id':str(point.id),'fact_id':(point.payload or {}).get('fact_id'),
                         'case_id':(point.payload or {}).get('case_id'),'reason':'outside_active_fact_set'}
                        for point in points if (point.payload or {}).get('fact_id') not in active_fact_ids
                    ]
                return active[:limit]
            fetch_limit*=2
