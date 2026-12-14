import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'package:echobox_app/features/detail/item_detail_page.dart';
import 'package:echobox_app/models/models.dart';
import 'package:echobox_app/providers/app_providers.dart';

class DigestPage extends ConsumerStatefulWidget {
  const DigestPage({super.key});

  @override
  ConsumerState<DigestPage> createState() => _DigestPageState();
}

class _DigestPageState extends ConsumerState<DigestPage> {
  String _digestType = 'daily';
  List<DigestSummary> _digests = [];
  bool _loading = false;
  bool _generating = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    if (!ref.read(appPrefsProvider).isConfigured) return;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final list = await ref.read(apiClientProvider).getDigests(type: _digestType);
      if (mounted) {
        setState(() {
          _digests = list;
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

  Future<void> _triggerGenerate() async {
    setState(() => _generating = true);
    try {
      final detail = await ref.read(apiClientProvider).generateDigest(
            digestType: _digestType,
            force: true,
          );
      await _load();
      if (mounted) {
        Navigator.push(
          context,
          MaterialPageRoute(builder: (_) => DigestDetailPage(digestId: detail.id)),
        );
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('生成失败：$e')),
        );
      }
    } finally {
      if (mounted) setState(() => _generating = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    ref.listen<int>(digestRefreshTickProvider, (_, __) => _load());
    return Scaffold(
      appBar: AppBar(
        title: const Text('日报与周报', style: TextStyle(fontWeight: FontWeight.w800)),
        actions: [
          Padding(
            padding: const EdgeInsets.only(right: 12),
            child: FilledButton.tonalIcon(
              onPressed: _generating ? null : _triggerGenerate,
              icon: _generating
                  ? const SizedBox(
                      width: 14,
                      height: 14,
                      child: CircularProgressIndicator(strokeWidth: 2),
                    )
                  : const Icon(Icons.auto_awesome_rounded, size: 16),
              label: Text(_digestType == 'daily' ? '生成今日日报' : '生成本周周报'),
            ),
          ),
        ],
      ),
      body: Column(
        children: [
          Container(
            color: Colors.white,
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 12),
            child: SegmentedButton<String>(
              segments: const [
                ButtonSegment(value: 'daily', label: Text('每日日报'), icon: Icon(Icons.today_rounded)),
                ButtonSegment(value: 'weekly', label: Text('跨天周报'), icon: Icon(Icons.date_range_rounded)),
              ],
              selected: {_digestType},
              onSelectionChanged: (sel) {
                setState(() => _digestType = sel.first);
                _load();
              },
            ),
          ),
          Expanded(
            child: _loading
                ? const Center(child: CircularProgressIndicator())
                : _error != null
                    ? Center(child: Text('加载失败：$_error'))
                    : _digests.isEmpty
                        ? Center(
                            child: Text(
                              _digestType == 'daily'
                                  ? '暂无日报，点右上角立即生成或等待每晚定时汇总'
                                  : '暂无周报，点右上角可一键做本周跨平台主题聚类',
                              style: const TextStyle(color: Color(0xFF6B7280)),
                            ),
                          )
                        : RefreshIndicator(
                            onRefresh: _load,
                            child: ListView.separated(
                              padding: const EdgeInsets.all(16),
                              itemCount: _digests.length,
                              separatorBuilder: (_, __) => const SizedBox(height: 10),
                              itemBuilder: (_, idx) {
                                final d = _digests[idx];
                                return Card(
                                  child: InkWell(
                                    borderRadius: BorderRadius.circular(16),
                                    onTap: () => Navigator.push(
                                      context,
                                      MaterialPageRoute(
                                        builder: (_) => DigestDetailPage(digestId: d.id),
                                      ),
                                    ),
                                    child: Padding(
                                      padding: const EdgeInsets.all(16),
                                      child: Column(
                                        crossAxisAlignment: CrossAxisAlignment.start,
                                        children: [
                                          Row(
                                            children: [
                                              Container(
                                                padding: const EdgeInsets.symmetric(
                                                    horizontal: 8, vertical: 3),
                                                decoration: BoxDecoration(
                                                  color: const Color(0xFFEFF6FF),
                                                  borderRadius: BorderRadius.circular(6),
                                                ),
                                                child: Text(
                                                  d.periodKey,
                                                  style: const TextStyle(
                                                    fontSize: 12,
                                                    fontWeight: FontWeight.w700,
                                                    color: Color(0xFF2563EB),
                                                  ),
                                                ),
                                              ),
                                              const SizedBox(width: 8),
                                              Text(
                                                '共 ${d.itemCount} 条情报',
                                                style: const TextStyle(
                                                    fontSize: 12, color: Color(0xFF6B7280)),
                                              ),
                                            ],
                                          ),
                                          const SizedBox(height: 8),
                                          Text(
                                            d.title,
                                            style: const TextStyle(
                                                fontSize: 16, fontWeight: FontWeight.w700),
                                          ),
                                          if (d.overview.isNotEmpty) ...[
                                            const SizedBox(height: 6),
                                            Text(
                                              d.overview,
                                              maxLines: 3,
                                              overflow: TextOverflow.ellipsis,
                                              style: const TextStyle(
                                                fontSize: 13.5,
                                                color: Color(0xFF4B5563),
                                                height: 1.45,
                                              ),
                                            ),
                                          ],
                                        ],
                                      ),
                                    ),
                                  ),
                                );
                              },
                            ),
                          ),
          ),
        ],
      ),
    );
  }
}

class DigestDetailPage extends ConsumerStatefulWidget {
  final String digestId;
  const DigestDetailPage({super.key, required this.digestId});

  @override
  ConsumerState<DigestDetailPage> createState() => _DigestDetailPageState();
}

class _DigestDetailPageState extends ConsumerState<DigestDetailPage> {
  DigestDetail? _detail;
  bool _loading = true;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    final detail = await ref.read(apiClientProvider).getDigestDetail(widget.digestId);
    if (mounted) {
      setState(() {
        _detail = detail;
        _loading = false;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _detail;
    return Scaffold(
      appBar: AppBar(
        title: Text(d?.periodKey ?? '情报杂志'),
        actions: [
          if (d != null)
            IconButton(
              icon: const Icon(Icons.copy_all_rounded),
              tooltip: '复制 Markdown',
              onPressed: () async {
                final md = await ref.read(apiClientProvider).exportDigestMarkdown(d.id);
                await Clipboard.setData(ClipboardData(text: md));
                if (context.mounted) {
                  ScaffoldMessenger.of(context).showSnackBar(
                    const SnackBar(content: Text('已复制整期 Markdown')),
                  );
                }
              },
            ),
        ],
      ),
      body: _loading || d == null
          ? const Center(child: CircularProgressIndicator())
          : ListView(
              padding: const EdgeInsets.all(16),
              children: [
                Text(
                  d.title,
                  style: const TextStyle(fontSize: 21, fontWeight: FontWeight.w800, height: 1.3),
                ),
                const SizedBox(height: 12),
                _buildOverviewCard(d),
                const SizedBox(height: 12),
                _buildCategoryStats(d),
                _buildTopPicks(d),
                _buildThemeClusters(d),
                _buildTodoHighlights(d),
                const SizedBox(height: 28),
              ],
            ),
    );
  }

  Widget _buildOverviewCard(DigestDetail d) {
    return Container(
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(
        color: const Color(0xFFEFF6FF),
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: const Color(0xFFBFDBFE)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            '本期速览 · 共 ${d.itemCount} 条',
            style: const TextStyle(
              fontSize: 13,
              fontWeight: FontWeight.w700,
              color: Color(0xFF1D4ED8),
            ),
          ),
          const SizedBox(height: 8),
          SelectableText(
            d.overview,
            style: const TextStyle(fontSize: 14.5, height: 1.55, color: Color(0xFF1E3A8A)),
          ),
        ],
      ),
    );
  }

  Widget _buildCategoryStats(DigestDetail d) {
    final stats = d.blocks['stats'] as Map<String, dynamic>? ?? {};
    final cats = stats['by_category'] as List<dynamic>? ?? [];
    if (cats.isEmpty) return const SizedBox.shrink();

    return Padding(
      padding: const EdgeInsets.only(bottom: 12),
      child: Card(
        child: Padding(
          padding: const EdgeInsets.all(16),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Text('关注领域分布', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
              const SizedBox(height: 10),
              ...cats.map((raw) {
                final c = raw as Map<String, dynamic>;
                final pct = (c['percent'] as num?)?.toDouble() ?? 0;
                return Padding(
                  padding: const EdgeInsets.only(bottom: 8),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        children: [
                          Text('${c['name']}', style: const TextStyle(fontSize: 13)),
                          const Spacer(),
                          Text(
                            '${c['count']} 条 (${pct.round()}%)',
                            style: const TextStyle(fontSize: 12, color: Color(0xFF6B7280)),
                          ),
                        ],
                      ),
                      const SizedBox(height: 4),
                      LinearProgressIndicator(
                        value: (pct / 100).clamp(0.0, 1.0),
                        minHeight: 6,
                        borderRadius: BorderRadius.circular(4),
                      ),
                    ],
                  ),
                );
              }),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildTopPicks(DigestDetail d) {
    final picks = d.blocks['top_picks'] as List<dynamic>? ?? [];
    if (picks.isEmpty) return const SizedBox.shrink();

    return Padding(
      padding: const EdgeInsets.only(bottom: 12),
      child: Card(
        child: Padding(
          padding: const EdgeInsets.all(16),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Row(
                children: [
                  Icon(Icons.workspace_premium_rounded, size: 18, color: Color(0xFFD97706)),
                  SizedBox(width: 6),
                  Text('本期最值得深看', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
                ],
              ),
              const SizedBox(height: 10),
              ...picks.map((raw) {
                final p = raw as Map<String, dynamic>;
                final itemId = p['item_id'] as String?;
                return ListTile(
                  contentPadding: EdgeInsets.zero,
                  title: Text(
                    p['title'] as String? ?? '',
                    style: const TextStyle(fontWeight: FontWeight.w700, fontSize: 14),
                  ),
                  subtitle: Text(p['reason'] as String? ?? ''),
                  trailing: itemId != null ? const Icon(Icons.chevron_right) : null,
                  onTap: itemId != null
                      ? () => Navigator.push(
                            context,
                            MaterialPageRoute(builder: (_) => ItemDetailPage(itemId: itemId)),
                          )
                      : null,
                );
              }),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildThemeClusters(DigestDetail d) {
    final clusters = d.blocks['theme_clusters'] as List<dynamic>? ?? [];
    if (clusters.isEmpty) return const SizedBox.shrink();

    return Column(
      children: clusters.map((raw) {
        final c = raw as Map<String, dynamic>;
        final itemIds = (c['item_ids'] as List<dynamic>? ?? []).map((e) => e.toString()).toList();
        return Padding(
          padding: const EdgeInsets.only(bottom: 12),
          child: Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    c['theme'] as String? ?? '主题复盘',
                    style: const TextStyle(fontSize: 15, fontWeight: FontWeight.w800),
                  ),
                  const SizedBox(height: 8),
                  SelectableText(
                    c['summary'] as String? ?? '',
                    style: const TextStyle(fontSize: 14, height: 1.55),
                  ),
                  if (itemIds.isNotEmpty) ...[
                    const SizedBox(height: 10),
                    Wrap(
                      spacing: 6,
                      runSpacing: 6,
                      children: itemIds.asMap().entries.map((entry) {
                        return ActionChip(
                          label: Text('溯源情报 #${entry.key + 1}', style: const TextStyle(fontSize: 12)),
                          onPressed: () => Navigator.push(
                            context,
                            MaterialPageRoute(
                              builder: (_) => ItemDetailPage(itemId: entry.value),
                            ),
                          ),
                        );
                      }).toList(),
                    ),
                  ],
                ],
              ),
            ),
          ),
        );
      }).toList(),
    );
  }

  Widget _buildTodoHighlights(DigestDetail d) {
    final todos = d.blocks['todo_highlights'] as List<dynamic>? ?? [];
    if (todos.isEmpty) return const SizedBox.shrink();

    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text('本期提取待办', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
            const SizedBox(height: 8),
            ...todos.map((raw) {
              final t = raw as Map<String, dynamic>;
              final due = t['due_hint'] as String?;
              return Padding(
                padding: const EdgeInsets.only(bottom: 6),
                child: Row(
                  children: [
                    const Icon(Icons.radio_button_unchecked, size: 16, color: Color(0xFF2563EB)),
                    const SizedBox(width: 8),
                    Expanded(
                      child: Text(
                        due != null && due.isNotEmpty ? '${t['title']}（$due）' : '${t['title']}',
                        style: const TextStyle(fontSize: 13.5),
                      ),
                    ),
                  ],
                ),
              );
            }),
          ],
        ),
      ),
    );
  }
}
