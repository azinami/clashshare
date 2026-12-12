"""分组来源链接：记住来源、一键更新（原地合并）、保护规则、定时更新。"""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import yaml

import app as app_module
from app import ApiError, db
from models import Node, Subscription, SubscriptionSource, User
from test_support import isolated_app, login

SOURCE_URL = 'https://sub.example.test/airport'


def ss(name, port=443, **extra):
    config = {'name': name, 'type': 'ss', 'server': f'{name.lower()}.example.test', 'port': port,
              'cipher': 'aes-128-gcm', 'password': 'pw'}
    config.update(extra)
    return config


def feed(*proxies):
    return yaml.safe_dump({'proxies': list(proxies)}, allow_unicode=True)


class SourceTestBase(unittest.TestCase):
    def setUp(self):
        self.app = isolated_app()
        app_module._subscription_cache.clear()
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        app_module._subscription_cache.clear()
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def make_group(self, name='机场', nodes=(), order_start=1, url=SOURCE_URL, interval=0):
        with self.app.app_context():
            sub = Subscription(name=name, subscription_token=f'tok-{name}')
            db.session.add(sub)
            db.session.flush()
            for offset, config in enumerate(nodes):
                node = Node(name=config['name'], original_name=config['name'], protocol=config['type'],
                            order=order_start + offset)
                node.set_config(config)
                node.subscriptions.append(sub)
                db.session.add(node)
            if url:
                sub.source = SubscriptionSource(subscription_id=sub.id, url=url, interval_hours=interval)
            db.session.commit()
            return sub.id

    def refresh(self, sub_id, content, force=False):
        with self.app.test_client() as client:
            login(client)
            with patch('app._fetch_subscription_content', return_value=content) as fetch:
                response = client.post(f'/api/subscriptions/{sub_id}/source/refresh', json={'force': force})
        return response, fetch

    def group_nodes(self, sub_id):
        with self.app.app_context():
            sub = db.session.get(Subscription, sub_id)
            return [(n.id, n.name, n.order, n.get_config()) for n in sorted(sub.nodes, key=lambda n: n.order)]

    def source(self, sub_id):
        with self.app.app_context():
            return app_module._serialize_subscription_source(db.session.get(SubscriptionSource, sub_id))


class RememberAndManageSourceTest(SourceTestBase):
    def test_batch_import_can_remember_source(self):
        sub_id = self.make_group(url=None)
        with self.app.test_client() as client:
            login(client)
            with patch('app._fetch_subscription_content', return_value=feed(ss('A'), ss('B'))):
                response = client.post('/api/nodes/batch-import', json={
                    'url': SOURCE_URL, 'subscription_id': sub_id, 'remember_source': True})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(response.get_json()['source_remembered'])
        source = self.source(sub_id)
        self.assertEqual(source['url'], SOURCE_URL)
        self.assertEqual(source['interval_hours'], 0)
        self.assertEqual(source['last_status'], 'success')

    def test_batch_import_without_group_or_flag_does_not_remember(self):
        sub_id = self.make_group(url=None)
        with self.app.test_client() as client:
            login(client)
            with patch('app._fetch_subscription_content', return_value=feed(ss('A'))):
                r1 = client.post('/api/nodes/batch-import', json={'url': SOURCE_URL, 'remember_source': True})
                r2 = client.post('/api/nodes/batch-import', json={'url': SOURCE_URL, 'subscription_id': sub_id})
        self.assertFalse(r1.get_json()['source_remembered'])
        self.assertFalse(r2.get_json()['source_remembered'])
        self.assertIsNone(self.source(sub_id))

    def test_put_validate_list_and_delete_source(self):
        sub_id = self.make_group(url=None)
        with self.app.test_client() as client:
            login(client)
            bad_interval = client.put(f'/api/subscriptions/{sub_id}/source', json={'url': SOURCE_URL, 'interval_hours': 5})
            bad_url = client.put(f'/api/subscriptions/{sub_id}/source', json={'url': 'ftp://x', 'interval_hours': 0})
            ok = client.put(f'/api/subscriptions/{sub_id}/source', json={'url': SOURCE_URL, 'interval_hours': 6})
            listed = client.get('/api/subscriptions').get_json()
            deleted = client.delete(f'/api/subscriptions/{sub_id}/source')
        self.assertEqual(bad_interval.status_code, 400)
        self.assertEqual(bad_url.status_code, 400)
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True))
        self.assertEqual(listed[0]['source']['interval_hours'], 6)
        self.assertEqual(listed[0]['source']['url'], SOURCE_URL)
        self.assertEqual(deleted.status_code, 200)
        self.assertIsNone(self.source(sub_id))

    def test_deleting_group_deletes_its_source(self):
        sub_id = self.make_group(nodes=[ss('A')])
        with self.app.test_client() as client:
            login(client)
            response = client.delete(f'/api/subscriptions/{sub_id}')
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(SubscriptionSource.query.count(), 0)

    def test_refresh_without_source_is_rejected(self):
        sub_id = self.make_group(url=None)
        response, fetch = self.refresh(sub_id, feed(ss('A')))
        self.assertEqual(response.status_code, 400)
        fetch.assert_not_called()


class InPlaceMergeTest(SourceTestBase):
    def test_merge_updates_in_place_appends_new_and_removes_missing(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B'), ss('C'), ss('E')], order_start=1)
        other_id = self.make_group(name='自建', nodes=[ss('X')], order_start=5, url=None)
        before = {name: node_id for node_id, name, _, _ in self.group_nodes(sub_id)}
        x_before = self.group_nodes(other_id)[0]
        with self.app.app_context():  # 用户在 clashshare 里给 C 改过名
            node = db.session.get(Node, before['C'])
            node.name = 'C-自定义'
            config = node.get_config()
            config['name'] = 'C-自定义'
            node.set_config(config)
            db.session.commit()

        response, _ = self.refresh(sub_id, feed(ss('A', port=8443), ss('C'), ss('E'), ss('D')))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertEqual((body['added'], body['updated'], body['removed'], body['unchanged']), (1, 1, 1, 2))
        self.assertEqual(body['status'], 'success')

        nodes = self.group_nodes(sub_id)
        by_name = {name: (node_id, order, config) for node_id, name, order, config in nodes}
        self.assertEqual(by_name['A'][0], before['A'])           # 同一个节点 ID
        self.assertEqual(by_name['A'][2]['port'], 8443)          # 配置已更新
        self.assertEqual(by_name['A'][1], 1)                     # 排序不变
        self.assertIn('C-自定义', by_name)                        # 自定义名称保留
        self.assertEqual(by_name['C-自定义'][0], before['C'])
        self.assertEqual(by_name['C-自定义'][2]['name'], 'C-自定义')
        self.assertNotIn('B', by_name)
        self.assertEqual(by_name['D'][1], 5)                     # 追加到本分组末尾（E 是 4）
        with self.app.app_context():
            self.assertIsNone(db.session.get(Node, before['B']))
            self.assertEqual(db.session.get(Node, x_before[0]).order, 6)  # 后面的节点整体后移
        self.assertEqual(self.source(sub_id)['last_status'], 'success')

    def test_unchanged_feed_writes_nothing(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B')])
        version = app_module._current_subscription_cache_version()
        with patch('app._invalidate_subscription_cache') as invalidate:
            with self.app.app_context():
                with patch('app._fetch_subscription_content', return_value=feed(ss('A'), ss('B'))):
                    result = app_module._refresh_subscription_source(sub_id, trigger='test')
        self.assertEqual(result['status'], 'unchanged')
        invalidate.assert_not_called()
        self.assertEqual(app_module._current_subscription_cache_version(), version)
        self.assertEqual(self.source(sub_id)['last_status'], 'unchanged')

    def test_changed_feed_invalidates_subscription_cache(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B')])
        version = app_module._current_subscription_cache_version()
        with self.app.app_context():
            with patch('app._fetch_subscription_content', return_value=feed(ss('A', port=1), ss('B'))):
                app_module._refresh_subscription_source(sub_id, trigger='test')
        self.assertGreater(app_module._current_subscription_cache_version(), version)

    def test_missing_node_shared_with_other_group_is_only_unlinked(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B'), ss('C')])
        other_id = self.make_group(name='自建', url=None)
        with self.app.app_context():
            b = Node.query.filter_by(name='B').one()
            b.subscriptions.append(db.session.get(Subscription, other_id))
            db.session.commit()
            b_id = b.id
        response, _ = self.refresh(sub_id, feed(ss('A'), ss('C')))
        self.assertEqual(response.get_json()['unlinked'], 1)
        with self.app.app_context():
            b = db.session.get(Node, b_id)
            self.assertIsNotNone(b)
            self.assertEqual([s.id for s in b.subscriptions], [other_id])

    def test_missing_node_referenced_by_chain_node_is_kept(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B'), ss('C')])
        with self.app.app_context():
            b = Node.query.filter_by(name='B').one()
            chain = Node(name='HK→B', original_name='HK→B', protocol='ss', order=99)
            chain.set_config(ss('HK→B', **{'dialer-proxy': 'B', '__chain_links': {'dialer': [b.id]}}))
            db.session.add(chain)
            db.session.commit()
            b_id = b.id
        response, _ = self.refresh(sub_id, feed(ss('A'), ss('C')))
        body = response.get_json()
        self.assertEqual((body['removed'], body['kept']), (0, 1))
        self.assertIn('仍被链式节点引用', body['message'])
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(Node, b_id))

    def test_user_assignment_survives_in_place_update(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B')])
        with self.app.app_context():
            user = User(username='Home', subscription_token='u1')
            user.subscriptions.append(db.session.get(Subscription, sub_id))
            db.session.add(user)
            db.session.commit()
        self.refresh(sub_id, feed(ss('A', port=2), ss('B')))
        with self.app.app_context():
            user = User.query.filter_by(username='Home').one()
            self.assertEqual([s.id for s in user.subscriptions], [sub_id])

    def test_duplicate_names_in_feed_match_in_order(self):
        sub_id = self.make_group(nodes=[ss('A', port=1), ss('A', port=2)])
        response, _ = self.refresh(sub_id, feed(ss('A', port=1), ss('A', port=3), ss('A', port=4)))
        body = response.get_json()
        self.assertEqual((body['added'], body['updated'], body['unchanged']), (1, 1, 1))
        self.assertEqual([c['port'] for _, _, _, c in self.group_nodes(sub_id)], [1, 3, 4])


class GuardTest(SourceTestBase):
    def test_empty_feed_is_skipped_and_nodes_kept(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B')])
        response, _ = self.refresh(sub_id, feed())
        self.assertEqual(response.status_code, 409)
        body = response.get_json()
        self.assertTrue(body['guard'])
        self.assertEqual((body['fetched'], body['current']), (0, 2))
        self.assertEqual(len(self.group_nodes(sub_id)), 2)
        source = self.source(sub_id)
        self.assertEqual(source['last_status'], 'skipped')
        self.assertIn('0 个节点', source['last_message'])
        self.assertIsNone(source['last_success_at'])

    def test_sharp_shrink_is_skipped(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B'), ss('C'), ss('D'), ss('E')])
        response, _ = self.refresh(sub_id, feed(ss('A'), ss('B')))
        self.assertEqual(response.status_code, 409)
        self.assertIn('骤减', response.get_json()['message'])
        self.assertEqual(len(self.group_nodes(sub_id)), 5)

    def test_half_is_still_allowed(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B'), ss('C'), ss('D')])
        response, _ = self.refresh(sub_id, feed(ss('A'), ss('B')))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(len(self.group_nodes(sub_id)), 2)

    def test_force_overrides_guard(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B'), ss('C')])
        response, _ = self.refresh(sub_id, feed(ss('A')), force=True)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(response.get_json()['message'].startswith('强制更新'))
        self.assertEqual([name for _, name, _, _ in self.group_nodes(sub_id)], ['A'])

    def test_empty_group_accepts_first_fill(self):
        sub_id = self.make_group(nodes=[])
        response, _ = self.refresh(sub_id, feed(ss('A'), ss('B')))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(len(self.group_nodes(sub_id)), 2)

    def test_fetch_error_is_recorded(self):
        sub_id = self.make_group(nodes=[ss('A')])
        with self.app.test_client() as client:
            login(client)
            with patch('app._fetch_subscription_content', side_effect=ApiError('获取订阅失败：HTTP 403', 502)):
                response = client.post(f'/api/subscriptions/{sub_id}/source/refresh', json={})
        self.assertEqual(response.status_code, 502)
        source = self.source(sub_id)
        self.assertEqual(source['last_status'], 'error')
        self.assertIn('403', source['last_message'])
        self.assertEqual(len(self.group_nodes(sub_id)), 1)


class TimerTest(SourceTestBase):
    def test_due_sources_respect_interval(self):
        now = datetime.utcnow()
        manual = self.make_group(name='手动', nodes=[ss('M')], interval=0)
        never = self.make_group(name='从未', nodes=[ss('N')], interval=6)
        recent = self.make_group(name='刚更新', nodes=[ss('R')], interval=6)
        stale = self.make_group(name='过期', nodes=[ss('S')], interval=6)
        with self.app.app_context():
            db.session.get(SubscriptionSource, recent).last_run_at = now - timedelta(hours=1)
            db.session.get(SubscriptionSource, stale).last_run_at = now - timedelta(hours=7)
            db.session.commit()
            due = app_module._due_subscription_sources(now)
        self.assertEqual(due, [never, stale])
        self.assertNotIn(manual, due)

    def test_run_once_refreshes_due_groups_and_skips_guarded(self):
        good = self.make_group(name='good', nodes=[ss('A')], interval=1)
        blocked = self.make_group(name='blocked', nodes=[ss('B1'), ss('B2')], interval=1)

        def fake_fetch(url):
            return feed(ss('A', port=9)) if 'good' in url else feed()

        with self.app.app_context():
            db.session.get(SubscriptionSource, good).url = 'https://good.example.test/s'
            db.session.get(SubscriptionSource, blocked).url = 'https://blocked.example.test/s'
            db.session.commit()
        with patch('app.app', self.app), patch('app._fetch_subscription_content', side_effect=fake_fetch):
            results = app_module.run_source_refresh_once()
        self.assertEqual(results, {good: 'success', blocked: 'skipped'})
        self.assertEqual(self.group_nodes(good)[0][3]['port'], 9)
        self.assertEqual(len(self.group_nodes(blocked)), 2)
        with patch('app.app', self.app), patch('app._fetch_subscription_content', side_effect=fake_fetch) as fetch:
            self.assertEqual(app_module.run_source_refresh_once(), {})  # 刚运行过，未到期
        fetch.assert_not_called()

    def test_run_once_skips_when_manual_refresh_holds_lock(self):
        self.assertTrue(app_module._source_refresh_lock.acquire(blocking=False))
        try:
            self.assertIsNone(app_module.run_source_refresh_once())
        finally:
            app_module._source_refresh_lock.release()


class SubscriptionOutputAfterRefreshTest(SourceTestBase):
    def test_user_subscription_reflects_refreshed_nodes(self):
        sub_id = self.make_group(nodes=[ss('A'), ss('B')])
        with self.app.app_context():
            user = User(username='Home', subscription_token='home-token-123456')
            user.subscriptions.append(db.session.get(Subscription, sub_id))
            db.session.add(user)
            db.session.commit()
        with self.app.test_client() as client:
            first = yaml.safe_load(client.get('/sub/user/home-token-123456').get_data(as_text=True))
        self.refresh(sub_id, feed(ss('A', port=7777), ss('B'), ss('C')))
        with self.app.test_client() as client:
            second = yaml.safe_load(client.get('/sub/user/home-token-123456').get_data(as_text=True))
        self.assertEqual([p['name'] for p in first['proxies']], ['A', 'B'])
        self.assertEqual([p['name'] for p in second['proxies']], ['A', 'B', 'C'])
        self.assertEqual(second['proxies'][0]['port'], 7777)


if __name__ == '__main__':
    unittest.main()
