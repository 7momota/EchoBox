import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'package:echobox_app/core/theme/app_theme.dart';
import 'package:echobox_app/core/utils/link_launcher.dart';
import 'package:echobox_app/models/models.dart';
import 'package:echobox_app/providers/app_providers.dart';
import 'package:echobox_app/widgets/blocks/summary_blocks_view.dart';

class ItemDetailPage extends ConsumerStatefulWidget {
  final String itemId;
  const ItemDetailPage({super.key, required this.itemId});

  @override
  ConsumerState<ItemDetailPage> createState() => _ItemDetailPageState();
}

class _ItemDetailPageState extends ConsumerState<ItemDetailPage> {
  ItemDetail? _detail;
  bool _loading = true;
  String? _error;
  final _chatCtrl = TextEditingController();
  bool _chatSending = false;
  List<ItemChatMessage> _chatMessages = [];

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _chatCtrl.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final api = ref.read(apiClientProvider);
      final detail = await api.getItemDetail(widget.itemId);
      if (!detail.isRead) {
        api.updateItem(widget.itemId, {'is_read': true}).ignore();
      }
      if (mounted) {
        setState(() {
          _detail = detail;
          _chatMessages = List.of(detail.chatMessages);
          _loading = false;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _error = e.toString();
          _loading = false;
        });
      }
    }
  }

  Future<void> _toggleStar() async {
    final d = _detail;
    if (d == null) return;
    final api = ref.read(apiClientProvider);
    final updated = await api.updateItem(d.id, {'is_starred': !d.isStarred});
    ref.read(feedRefreshTickProvider.notifier).state++;
    setState(() => _detail = updated);
  }

  Future<void> _toggleArchive() async {
    final d = _detail;
    if (d == null) return;
    final api = ref.read(apiClientProvider);
    final updated = await api.updateItem(d.id, {'is_archived': !d.isArchived});
    ref.read(feedRefreshTickProvider.notifier).state++;
    setState(() => _detail = updated);
    if (mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text(updated.isArchived ? '已归档' : '已取消归档')),
      );
    }
  }

  Future<void> _retry({required bool reparse}) async {
    final d = _detail;
    if (d == null) return;
    await ref.read(apiClientProvider).retryItem(d.id, reparse: reparse);
    ref.read(feedRefreshTickProvider.notifier).state++;
    if (mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text(reparse ? '已重新入队抓取并总结，请稍后下拉刷新' : '已使用当前模型重新总结')),
      );
    }
    await _load();
  }

  Future<void> _copyMarkdown() async {
    final d = _detail;
    if (d == null) return;
    final md = await ref.read(apiClientProvider).exportItemMarkdown(d.id);
    await Clipboard.setData(ClipboardData(text: md));
    if (mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('已复制标准 Markdown 到剪贴板')),
      );
    }
  }

  Future<void> _deleteItem() async {
    final d = _detail;
    if (d == null) return;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('确认删除？'),
        content: const Text('将同时删除云端存储的摘要与本地压缩截图，不可恢复。'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('取消')),
          FilledButton(
            style: FilledButton.styleFrom(backgroundColor: const Color(0xFFDC2626)),
            onPressed: () => Navigator.pop(ctx, true),
            child: const Text('删除'),
          ),
        ],
      ),
    );
    if (confirmed != true) return;
    await ref.read(apiClientProvider).deleteItem(d.id);
    ref.read(feedRefreshTickProvider.notifier).state++;
    ref.read(todoRefreshTickProvider.notifier).state++;
    if (mounted) Navigator.pop(context);
  }

  void _openFullImage(String imageUrl) {
    Navigator.push(
      context,
      MaterialPageRoute(
        builder: (_) => Scaffold(
          backgroundColor: Colors.black,
          appBar: AppBar(
            backgroundColor: Colors.black,
            foregroundColor: Colors.white,
            title: const Text('原图预览'),
          ),
          body: Center(
            child: InteractiveViewer(
              minScale: 0.8,
              maxScale: 5.0,
              child: Image.network(imageUrl),
            ),
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final d = _detail;
    final api = ref.read(apiClientProvider);

    return Scaffold(
      appBar: AppBar(
        title: const Text('情报详情'),
        actions: [
          if (d != null) ...[
            IconButton(
              icon: Icon(
                d.isStarred ? Icons.star_rounded : Icons.star_border_rounded,
                color: d.isStarred ? const Color(0xFFF59E0B) : null,
              ),
              onPressed: _toggleStar,
              tooltip: '标星',
            ),
            IconButton(
              icon: const Icon(Icons.copy_all_rounded),
              onPressed: _copyMarkdown,
              tooltip: '复制 Markdown',
            ),
            PopupMenuButton<String>(
              onSelected: (value) {
                switch (value) {
                  case 'retry_reparse':
                    _retry(reparse: true);
                    break;
                  case 'retry_llm':
                    _retry(reparse: false);
                    break;
                  case 'archive':
                    _toggleArchive();
                    break;
                  case 'delete':
                    _deleteItem();
                    break;
                }
              },
              itemBuilder: (_) => [
                const PopupMenuItem(value: 'retry_reparse', child: Text('重新抓取并总结')),
                const PopupMenuItem(value: 'retry_llm', child: Text('仅重调模型总结')),
                PopupMenuItem(
                  value: 'archive',
                  child: Text(d.isArchived ? '取消归档' : '归档此卡片'),
                ),
                const PopupMenuItem(
                  value: 'delete',
                  child: Text('删除条目', style: TextStyle(color: Color(0xFFDC2626))),
                ),
              ],
            ),
          ],
        ],
      ),
      body: _loading
          ? const Center(child: CircularProgressIndicator())
          : _error != null
              ? Center(
                  child: Padding(
                    padding: const EdgeInsets.all(24),
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Text('加载失败：$_error', textAlign: TextAlign.center),
                        const SizedBox(height: 12),
                        FilledButton(onPressed: _load, child: const Text('重试')),
                      ],
                    ),
                  ),
                )
              : RefreshIndicator(
                  onRefresh: _load,
                  child: ListView(
                    padding: const EdgeInsets.all(16),
                    children: [
                      _buildHeaderCard(d!),
                      if (d.status == 'degraded' || d.status == 'failed') ...[
                        const SizedBox(height: 12),
                        _buildStatusBanner(d),
                      ],
                      if (d.userNote != null && d.userNote!.isNotEmpty) ...[
                        const SizedBox(height: 12),
                        Container(
                          padding: const EdgeInsets.all(14),
                          decoration: BoxDecoration(
                            color: const Color(0xFFFEF3C7),
                            borderRadius: BorderRadius.circular(14),
                          ),
                          child: Text(
                            '📌 我的批注：${d.userNote}',
                            style: const TextStyle(fontSize: 13.5, color: Color(0xFF92400E)),
                          ),
                        ),
                      ],
                      if (d.mediaPath != null) ...[
                        const SizedBox(height: 12),
                        GestureDetector(
                          onTap: () => _openFullImage(api.mediaUrl(d.mediaPath!)),
                          child: ClipRRect(
                            borderRadius: BorderRadius.circular(16),
                            child: ConstrainedBox(
                              constraints: const BoxConstraints(maxHeight: 320),
                              child: Image.network(
                                api.mediaUrl(d.mediaPath!),
                                fit: BoxFit.cover,
                                width: double.infinity,
                              ),
                            ),
                          ),
                        ),
                      ],
                      if ((d.parsedMeta['gallery'] as List<dynamic>?)?.isNotEmpty == true) ...[
                        const SizedBox(height: 12),
                        _buildGalleryCard(d, api),
                      ],
                      const SizedBox(height: 14),
                      if (d.summaryBlocks != null)
                        SummaryBlocksView(
                          summaryBlocks: d.summaryBlocks!,
                          fallbackBvid: d.parsedMeta['bvid'] as String?,
                        )
                      else if (d.status == 'pending' || d.status == 'processing')
                        const Card(
                          child: Padding(
                            padding: EdgeInsets.all(20),
                            child: Row(
                              children: [
                                SizedBox(
                                  width: 18,
                                  height: 18,
                                  child: CircularProgressIndicator(strokeWidth: 2),
                                ),
                                SizedBox(width: 12),
                                Text('云端正在解析并生成分块总结，稍后下拉刷新...'),
                              ],
                            ),
                          ),
                        ),
                      if (d.todos.isNotEmpty) ...[
                        const SizedBox(height: 4),
                        _buildLinkedTodos(d.todos),
                      ],
                      const SizedBox(height: 8),
                      _buildFollowUpChatCard(d),
                      if (d.rawUrl != null && d.rawUrl!.isNotEmpty) ...[
                        const SizedBox(height: 12),
                        OutlinedButton.icon(
                          icon: const Icon(Icons.open_in_new_rounded, size: 18),
                          label: const Text('打开原链接'),
                          onPressed: () => LinkLauncher.openExternalUrl(d.rawUrl!),
                        ),
                      ],
                      const SizedBox(height: 32),
                    ],
                  ),
                ),
    );
  }

  Widget _buildHeaderCard(ItemDetail d) {
    final meta = AppTheme.sourceMeta(d.sourceType);
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                  decoration: BoxDecoration(
                    color: meta.color.withAlpha(26),
                    borderRadius: BorderRadius.circular(8),
                  ),
                  child: Row(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Icon(meta.icon, size: 14, color: meta.color),
                      const SizedBox(width: 4),
                      Text(
                        meta.label,
                        style: TextStyle(
                          fontSize: 12,
                          fontWeight: FontWeight.w700,
                          color: meta.color,
                        ),
                      ),
                    ],
                  ),
                ),
                const SizedBox(width: 8),
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                  decoration: BoxDecoration(
                    color: const Color(0xFFF3F4F6),
                    borderRadius: BorderRadius.circular(8),
                  ),
                  child: Text(d.category, style: const TextStyle(fontSize: 12)),
                ),
                const Spacer(),
                Text(
                  _formatLocalTime(d.createdAt),
                  style: const TextStyle(fontSize: 12, color: Color(0xFF6B7280)),
                ),
              ],
            ),
            const SizedBox(height: 10),
            SelectableText(
              d.parsedTitle ?? '未命名情报',
              style: const TextStyle(fontSize: 18, fontWeight: FontWeight.w800, height: 1.35),
            ),
            if (d.tags.isNotEmpty) ...[
              const SizedBox(height: 10),
              Wrap(
                spacing: 6,
                runSpacing: 6,
                children: d.tags
                    .map(
                      (t) => Container(
                        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                        decoration: BoxDecoration(
                          color: const Color(0xFFEFF6FF),
                          borderRadius: BorderRadius.circular(6),
                        ),
                        child: Text(
                          '#$t',
                          style: const TextStyle(fontSize: 11.5, color: Color(0xFF2563EB)),
                        ),
                      ),
                    )
                    .toList(),
              ),
            ],
          ],
        ),
      ),
    );
  }

  String _formatLocalTime(String iso) {
    final dt = DateTime.tryParse(iso)?.toLocal();
    if (dt == null) {
      return iso.length >= 16 ? iso.substring(5, 16).replaceFirst('T', ' ') : iso;
    }
    String p(int n) => n.toString().padLeft(2, '0');
    return '${p(dt.month)}-${p(dt.day)} ${p(dt.hour)}:${p(dt.minute)}';
  }

  Widget _buildGalleryCard(ItemDetail d, dynamic api) {
    final rawList = (d.parsedMeta['gallery'] as List<dynamic>? ?? []);
    final entries = rawList
        .map((e) {
          if (e is String) return (path: e, caption: '');
          if (e is Map) {
            return (
              path: (e['path'] ?? '').toString(),
              caption: (e['caption'] ?? '').toString(),
            );
          }
          return (path: '', caption: '');
        })
        .where((e) => e.path.isNotEmpty)
        .toList();
    if (entries.isEmpty) return const SizedBox.shrink();

    return Card(
      child: Padding(
        padding: const EdgeInsets.all(14),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.photo_library_outlined, size: 17, color: Color(0xFF2563EB)),
                const SizedBox(width: 6),
                Text(
                  '${d.sourceType == "bilibili" ? "视频关键帧画面" : "文章配图"}（共 ${entries.length} 张，已参与 AI 识图）',
                  style: const TextStyle(fontSize: 13.5, fontWeight: FontWeight.w700),
                ),
              ],
            ),
            const SizedBox(height: 10),
            SizedBox(
              height: 124,
              child: ListView.separated(
                scrollDirection: Axis.horizontal,
                itemCount: entries.length,
                separatorBuilder: (_, __) => const SizedBox(width: 10),
                itemBuilder: (_, idx) {
                  final entry = entries[idx];
                  final url = api.mediaUrl(entry.path) as String;
                  return GestureDetector(
                    onTap: () => _openFullImage(url),
                    child: ClipRRect(
                      borderRadius: BorderRadius.circular(10),
                      child: Stack(
                        children: [
                          Image.network(
                            url,
                            width: 150,
                            height: 124,
                            fit: BoxFit.cover,
                          ),
                          if (entry.caption.isNotEmpty)
                            Positioned(
                              left: 0,
                              right: 0,
                              bottom: 0,
                              child: Container(
                                color: Colors.black54,
                                padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 3),
                                child: Text(
                                  entry.caption,
                                  maxLines: 1,
                                  overflow: TextOverflow.ellipsis,
                                  style: const TextStyle(fontSize: 11, color: Colors.white),
                                ),
                              ),
                            ),
                        ],
                      ),
                    ),
                  );
                },
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildStatusBanner(ItemDetail d) {
    final isFailed = d.status == 'failed';
    final bg = isFailed ? const Color(0xFFFEF2F2) : const Color(0xFFFFFBEB);
    final border = isFailed ? const Color(0xFFFECACA) : const Color(0xFFFDE68A);
    final fg = isFailed ? const Color(0xFFB91C1C) : const Color(0xFFB45309);
    final hint = isFailed
        ? '解析失败：${d.errorMessage ?? "请检查 API Key 或网络后重试"}'
        : '已采用降级模式总结（${d.degradedReason ?? "部分原始内容受限"}），如更新 Cookie 后可点重试';

    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: bg,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: border),
      ),
      child: Row(
        children: [
          Icon(isFailed ? Icons.error_outline : Icons.info_outline, color: fg, size: 18),
          const SizedBox(width: 8),
          Expanded(child: Text(hint, style: TextStyle(fontSize: 12.5, color: fg))),
          TextButton(
            onPressed: () => _retry(reparse: true),
            child: const Text('重试'),
          ),
        ],
      ),
    );
  }

  Future<void> _sendFollowUp(String text) async {
    final d = _detail;
    final msg = text.trim();
    if (d == null || msg.isEmpty || _chatSending) return;
    _chatCtrl.clear();
    setState(() => _chatSending = true);
    try {
      final res = await ref.read(apiClientProvider).chatWithItem(d.id, message: msg);
      if (mounted) {
        setState(() {
          _chatMessages = [..._chatMessages, res.userMessage, res.assistantMessage];
          _chatSending = false;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() => _chatSending = false);
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('追问失败：$e')));
      }
    }
  }

  Future<void> _clearFollowUp() async {
    final d = _detail;
    if (d == null) return;
    await ref.read(apiClientProvider).clearItemChat(d.id);
    if (mounted) setState(() => _chatMessages = []);
  }

  Widget _buildFollowUpChatCard(ItemDetail d) {
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(14),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.auto_awesome, size: 17, color: Color(0xFF7C3AED)),
                const SizedBox(width: 6),
                const Text('追问 AI', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
                const Spacer(),
                if (_chatMessages.isNotEmpty)
                  TextButton(
                    onPressed: _clearFollowUp,
                    child: const Text('清空', style: TextStyle(fontSize: 12)),
                  ),
              ],
            ),
            if (_chatMessages.isEmpty)
              const Padding(
                padding: EdgeInsets.symmetric(vertical: 6),
                child: Text(
                  '基于这条情报的原文、字幕、热评与配图，随时向 AI 追问细节。',
                  style: TextStyle(fontSize: 12.5, color: Color(0xFF6B7280)),
                ),
              )
            else
              ..._chatMessages.map(
                (m) => Align(
                  alignment: m.role == 'user' ? Alignment.centerRight : Alignment.centerLeft,
                  child: Container(
                    margin: const EdgeInsets.only(bottom: 8),
                    padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
                    decoration: BoxDecoration(
                      color: m.role == 'user' ? AppTheme.primaryColor : const Color(0xFFF3F4F6),
                      borderRadius: BorderRadius.circular(12),
                    ),
                    child: SelectableText(
                      m.content,
                      style: TextStyle(
                        fontSize: 13.5,
                        height: 1.5,
                        color: m.role == 'user' ? Colors.white : const Color(0xFF111827),
                      ),
                    ),
                  ),
                ),
              ),
            const SizedBox(height: 8),
            Row(
              children: [
                Expanded(
                  child: TextField(
                    controller: _chatCtrl,
                    textInputAction: TextInputAction.send,
                    onSubmitted: _sendFollowUp,
                    decoration: const InputDecoration(
                      hintText: '继续追问这条情报的细节...',
                      isDense: true,
                      border: OutlineInputBorder(),
                    ),
                  ),
                ),
                const SizedBox(width: 8),
                FilledButton(
                  onPressed: _chatSending ? null : () => _sendFollowUp(_chatCtrl.text),
                  child: _chatSending
                      ? const SizedBox(
                          width: 16,
                          height: 16,
                          child: CircularProgressIndicator(strokeWidth: 2, color: Colors.white),
                        )
                      : const Text('发送'),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildLinkedTodos(List<TodoItem> todos) {
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Row(
              children: [
                Icon(Icons.task_alt_rounded, size: 18, color: Color(0xFF2563EB)),
                SizedBox(width: 6),
                Text('关联待办', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
              ],
            ),
            const SizedBox(height: 6),
            ...todos.map(
              (td) => CheckboxListTile(
                contentPadding: EdgeInsets.zero,
                dense: true,
                value: td.isCompleted,
                title: Text(
                  td.title,
                  style: TextStyle(
                    decoration: td.isCompleted ? TextDecoration.lineThrough : null,
                    color: td.isCompleted ? const Color(0xFF9CA3AF) : null,
                  ),
                ),
                subtitle: td.dueHint != null ? Text('⏰ ${td.dueHint}') : null,
                onChanged: (val) async {
                  await ref
                      .read(apiClientProvider)
                      .updateTodo(td.id, {'is_completed': val ?? false});
                  ref.read(todoRefreshTickProvider.notifier).state++;
                  await _load();
                },
              ),
            ),
          ],
        ),
      ),
    );
  }
}
