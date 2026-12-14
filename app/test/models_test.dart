import 'package:flutter_test/flutter_test.dart';

import 'package:echobox_app/models/models.dart';

void main() {
  test('ItemDetail parses structured JSON summary blocks and todos', () {
    final detail = ItemDetail.fromJson({
      'id': '01TEST',
      'connector': 'wecom',
      'source_type': 'bilibili',
      'status': 'completed',
      'parsed_title': 'B站测试视频',
      'summary_tldr': '一句话省流',
      'category': '游戏攻略',
      'tags': ['B站', '配装'],
      'is_read': false,
      'is_starred': true,
      'is_archived': false,
      'created_at': '2026-12-03T10:00:00Z',
      'updated_at': '2026-12-03T10:00:00Z',
      'parsed_meta': {'bvid': 'BV1xx411c7mD'},
      'summary_blocks': {
        'schema_version': 1,
        'tldr': '一句话省流',
        'blocks': [
          {
            'type': 'timeline',
            'title': '章节大纲',
            'bvid': 'BV1xx411c7mD',
            'items': [
              {'time_sec': 75, 'time_label': '01:15', 'summary': '配装推荐'}
            ]
          }
        ]
      },
      'todos': [
        {
          'id': '01TODO',
          'item_id': '01TEST',
          'title': '周末测试配装',
          'is_completed': false,
          'created_at': '2026-12-03T10:00:00Z'
        }
      ]
    });

    expect(detail.sourceType, 'bilibili');
    expect(detail.isStarred, true);
    expect(detail.parsedMeta['bvid'], 'BV1xx411c7mD');
    expect(detail.todos.length, 1);
    expect(detail.todos.first.title, '周末测试配装');
  });
}
