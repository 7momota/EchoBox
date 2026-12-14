import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'package:echobox_app/core/theme/app_theme.dart';
import 'package:echobox_app/features/detail/item_detail_page.dart';
import 'package:echobox_app/models/models.dart';
import 'package:echobox_app/providers/app_providers.dart';

class TodosPage extends ConsumerStatefulWidget {
  const TodosPage({super.key});

  @override
  ConsumerState<TodosPage> createState() => _TodosPageState();
}

class _TodosPageState extends ConsumerState<TodosPage> {
  String _filter = 'false'; // false = pending, true = completed, all = all
  List<TodoItem> _todos = [];
  bool _loading = false;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    if (!ref.read(appPrefsProvider).isConfigured) return;
    setState(() => _loading = true);
    try {
      final list = await ref.read(apiClientProvider).getTodos(completed: _filter);
      if (mounted) {
        setState(() {
          _todos = list;
          _loading = false;
        });
      }
    } catch (_) {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _showAddTodoDialog() async {
    final titleCtrl = TextEditingController();
    final dueCtrl = TextEditingController();
    final created = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('新建待办'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            TextField(
              controller: titleCtrl,
              autofocus: true,
              decoration: const InputDecoration(hintText: '待办内容'),
            ),
            const SizedBox(height: 10),
            TextField(
              controller: dueCtrl,
              decoration: const InputDecoration(hintText: '时间提示（可选，如 本周末）'),
            ),
          ],
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('取消')),
          FilledButton(
            onPressed: () async {
              if (titleCtrl.text.trim().isEmpty) return;
              await ref.read(apiClientProvider).createTodo(
                    title: titleCtrl.text.trim(),
                    dueHint: dueCtrl.text.trim(),
                  );
              if (ctx.mounted) Navigator.pop(ctx, true);
            },
            child: const Text('添加'),
          ),
        ],
      ),
    );
    if (created == true) _load();
  }

  @override
  Widget build(BuildContext context) {
    ref.listen<int>(todoRefreshTickProvider, (_, __) => _load());
    return Scaffold(
      appBar: AppBar(
        title: const Text('待办清单', style: TextStyle(fontWeight: FontWeight.w800)),
      ),
      floatingActionButton: FloatingActionButton(
        onPressed: _showAddTodoDialog,
        child: const Icon(Icons.add_task_rounded),
      ),
      body: Column(
        children: [
          Container(
            color: Colors.white,
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 12),
            child: SegmentedButton<String>(
              segments: const [
                ButtonSegment(value: 'false', label: Text('待完成')),
                ButtonSegment(value: 'true', label: Text('已完成')),
                ButtonSegment(value: 'all', label: Text('全部')),
              ],
              selected: {_filter},
              onSelectionChanged: (sel) {
                setState(() => _filter = sel.first);
                _load();
              },
            ),
          ),
          Expanded(
            child: _loading
                ? const Center(child: CircularProgressIndicator())
                : _todos.isEmpty
                    ? const Center(
                        child: Text(
                          '暂无待办，AI 会自动从你的文字、截图和链接中提取待办提醒',
                          style: TextStyle(color: Color(0xFF6B7280)),
                        ),
                      )
                    : RefreshIndicator(
                        onRefresh: _load,
                        child: ListView.separated(
                          padding: const EdgeInsets.fromLTRB(16, 12, 16, 90),
                          itemCount: _todos.length,
                          separatorBuilder: (_, __) => const SizedBox(height: 8),
                          itemBuilder: (_, idx) => _buildTodoCard(_todos[idx]),
                        ),
                      ),
          ),
        ],
      ),
    );
  }

  Widget _buildTodoCard(TodoItem todo) {
    final sourceMeta =
        todo.itemSourceType != null ? AppTheme.sourceMeta(todo.itemSourceType!) : null;
    return Card(
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 6),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Checkbox(
                  value: todo.isCompleted,
                  onChanged: (val) async {
                    await ref
                        .read(apiClientProvider)
                        .updateTodo(todo.id, {'is_completed': val ?? false});
                    _load();
                  },
                ),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        todo.title,
                        style: TextStyle(
                          fontSize: 15,
                          fontWeight: FontWeight.w600,
                          decoration: todo.isCompleted ? TextDecoration.lineThrough : null,
                          color: todo.isCompleted ? const Color(0xFF9CA3AF) : null,
                        ),
                      ),
                      if (todo.dueHint != null && todo.dueHint!.isNotEmpty)
                        Padding(
                          padding: const EdgeInsets.only(top: 2),
                          child: Text(
                            '⏰ ${todo.dueHint}',
                            style: const TextStyle(fontSize: 12, color: Color(0xFFD97706)),
                          ),
                        ),
                    ],
                  ),
                ),
                IconButton(
                  icon: const Icon(Icons.delete_outline, size: 19, color: Color(0xFF9CA3AF)),
                  onPressed: () async {
                    await ref.read(apiClientProvider).deleteTodo(todo.id);
                    _load();
                  },
                ),
              ],
            ),
            if (todo.itemId != null)
              Padding(
                padding: const EdgeInsets.fromLTRB(44, 0, 12, 8),
                child: InkWell(
                  borderRadius: BorderRadius.circular(8),
                  onTap: () => Navigator.push(
                    context,
                    MaterialPageRoute(builder: (_) => ItemDetailPage(itemId: todo.itemId!)),
                  ),
                  child: Container(
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
                    decoration: BoxDecoration(
                      color: const Color(0xFFF3F4F6),
                      borderRadius: BorderRadius.circular(8),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        if (sourceMeta != null) ...[
                          Icon(sourceMeta.icon, size: 13, color: sourceMeta.color),
                          const SizedBox(width: 5),
                        ],
                        Flexible(
                          child: Text(
                            '来源：${todo.itemTitle ?? "查看原情报卡片"}',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(fontSize: 12, color: Color(0xFF4B5563)),
                          ),
                        ),
                        const SizedBox(width: 4),
                        const Icon(Icons.open_in_new_rounded, size: 12, color: Color(0xFF6B7280)),
                      ],
                    ),
                  ),
                ),
              ),
          ],
        ),
      ),
    );
  }
}
