class TodoItem {
  final String id;
  final String? itemId;
  final String? itemTitle;
  final String? itemSourceType;
  final String title;
  final String? dueHint;
  final String? dueDate;
  final String priority;
  final bool isCompleted;
  final String? completedAt;
  final String createdAt;

  const TodoItem({
    required this.id,
    this.itemId,
    this.itemTitle,
    this.itemSourceType,
    required this.title,
    this.dueHint,
    this.dueDate,
    this.priority = 'normal',
    this.isCompleted = false,
    this.completedAt,
    required this.createdAt,
  });

  factory TodoItem.fromJson(Map<String, dynamic> json) {
    return TodoItem(
      id: json['id'] as String,
      itemId: json['item_id'] as String?,
      itemTitle: json['item_title'] as String?,
      itemSourceType: json['item_source_type'] as String?,
      title: json['title'] as String? ?? '',
      dueHint: json['due_hint'] as String?,
      dueDate: json['due_date'] as String?,
      priority: json['priority'] as String? ?? 'normal',
      isCompleted: json['is_completed'] as bool? ?? false,
      completedAt: json['completed_at'] as String?,
      createdAt: json['created_at'] as String? ?? '',
    );
  }
}

class ItemSummary {
  final String id;
  final String connector;
  final String sourceType;
  final String status;
  final String? degradedReason;
  final String? errorMessage;
  final String? rawUrl;
  final String? userNote;
  final String? thumbPath;
  final String? parsedTitle;
  final String? summaryTldr;
  final String category;
  final List<String> tags;
  final bool isRead;
  final bool isStarred;
  final bool isArchived;
  final String createdAt;
  final String updatedAt;

  const ItemSummary({
    required this.id,
    required this.connector,
    required this.sourceType,
    required this.status,
    this.degradedReason,
    this.errorMessage,
    this.rawUrl,
    this.userNote,
    this.thumbPath,
    this.parsedTitle,
    this.summaryTldr,
    required this.category,
    required this.tags,
    required this.isRead,
    required this.isStarred,
    required this.isArchived,
    required this.createdAt,
    required this.updatedAt,
  });

  factory ItemSummary.fromJson(Map<String, dynamic> json) {
    return ItemSummary(
      id: json['id'] as String,
      connector: json['connector'] as String? ?? 'app_manual',
      sourceType: json['source_type'] as String? ?? 'text',
      status: json['status'] as String? ?? 'pending',
      degradedReason: json['degraded_reason'] as String?,
      errorMessage: json['error_message'] as String?,
      rawUrl: json['raw_url'] as String?,
      userNote: json['user_note'] as String?,
      thumbPath: json['thumb_path'] as String?,
      parsedTitle: json['parsed_title'] as String?,
      summaryTldr: json['summary_tldr'] as String?,
      category: json['category'] as String? ?? '未分类',
      tags: (json['tags'] as List<dynamic>? ?? []).map((e) => e.toString()).toList(),
      isRead: json['is_read'] as bool? ?? false,
      isStarred: json['is_starred'] as bool? ?? false,
      isArchived: json['is_archived'] as bool? ?? false,
      createdAt: json['created_at'] as String? ?? '',
      updatedAt: json['updated_at'] as String? ?? '',
    );
  }
}

class ItemChatMessage {
  final String id;
  final String itemId;
  final String role;
  final String content;
  final String createdAt;

  const ItemChatMessage({
    required this.id,
    required this.itemId,
    required this.role,
    required this.content,
    required this.createdAt,
  });

  factory ItemChatMessage.fromJson(Map<String, dynamic> json) {
    return ItemChatMessage(
      id: json['id'] as String? ?? '',
      itemId: json['item_id'] as String? ?? '',
      role: json['role'] as String? ?? 'assistant',
      content: json['content'] as String? ?? '',
      createdAt: json['created_at'] as String? ?? '',
    );
  }
}

class ItemDetail extends ItemSummary {
  final String? rawText;
  final String? mediaPath;
  final String? parsedContent;
  final Map<String, dynamic> parsedMeta;
  final Map<String, dynamic>? summaryBlocks;
  final List<TodoItem> todos;
  final List<ItemChatMessage> chatMessages;

  const ItemDetail({
    required super.id,
    required super.connector,
    required super.sourceType,
    required super.status,
    super.degradedReason,
    super.errorMessage,
    super.rawUrl,
    super.userNote,
    super.thumbPath,
    super.parsedTitle,
    super.summaryTldr,
    required super.category,
    required super.tags,
    required super.isRead,
    required super.isStarred,
    required super.isArchived,
    required super.createdAt,
    required super.updatedAt,
    this.rawText,
    this.mediaPath,
    this.parsedContent,
    required this.parsedMeta,
    this.summaryBlocks,
    required this.todos,
    this.chatMessages = const [],
  });

  factory ItemDetail.fromJson(Map<String, dynamic> json) {
    final base = ItemSummary.fromJson(json);
    return ItemDetail(
      id: base.id,
      connector: base.connector,
      sourceType: base.sourceType,
      status: base.status,
      degradedReason: base.degradedReason,
      errorMessage: base.errorMessage,
      rawUrl: base.rawUrl,
      userNote: base.userNote,
      thumbPath: base.thumbPath,
      parsedTitle: base.parsedTitle,
      summaryTldr: base.summaryTldr,
      category: base.category,
      tags: base.tags,
      isRead: base.isRead,
      isStarred: base.isStarred,
      isArchived: base.isArchived,
      createdAt: base.createdAt,
      updatedAt: base.updatedAt,
      rawText: json['raw_text'] as String?,
      mediaPath: json['media_path'] as String?,
      parsedContent: json['parsed_content'] as String?,
      parsedMeta: (json['parsed_meta'] as Map<String, dynamic>?) ?? {},
      summaryBlocks: json['summary_blocks'] as Map<String, dynamic>?,
      todos: (json['todos'] as List<dynamic>? ?? [])
          .map((e) => TodoItem.fromJson(e as Map<String, dynamic>))
          .toList(),
      chatMessages: (json['chat_messages'] as List<dynamic>? ?? [])
          .map((e) => ItemChatMessage.fromJson(e as Map<String, dynamic>))
          .toList(),
    );
  }
}

class DigestSummary {
  final String id;
  final String digestType;
  final String periodKey;
  final int itemCount;
  final String title;
  final String overview;
  final String status;
  final String createdAt;

  const DigestSummary({
    required this.id,
    required this.digestType,
    required this.periodKey,
    required this.itemCount,
    required this.title,
    required this.overview,
    required this.status,
    required this.createdAt,
  });

  factory DigestSummary.fromJson(Map<String, dynamic> json) {
    return DigestSummary(
      id: json['id'] as String,
      digestType: json['digest_type'] as String? ?? 'daily',
      periodKey: json['period_key'] as String? ?? '',
      itemCount: json['item_count'] as int? ?? 0,
      title: json['title'] as String? ?? '',
      overview: json['overview'] as String? ?? '',
      status: json['status'] as String? ?? 'completed',
      createdAt: json['created_at'] as String? ?? '',
    );
  }
}

class DigestDetail extends DigestSummary {
  final List<String> itemIds;
  final Map<String, dynamic> blocks;
  final String? markdownCache;

  const DigestDetail({
    required super.id,
    required super.digestType,
    required super.periodKey,
    required super.itemCount,
    required super.title,
    required super.overview,
    required super.status,
    required super.createdAt,
    required this.itemIds,
    required this.blocks,
    this.markdownCache,
  });

  factory DigestDetail.fromJson(Map<String, dynamic> json) {
    final base = DigestSummary.fromJson(json);
    return DigestDetail(
      id: base.id,
      digestType: base.digestType,
      periodKey: base.periodKey,
      itemCount: base.itemCount,
      title: base.title,
      overview: base.overview,
      status: base.status,
      createdAt: base.createdAt,
      itemIds: (json['item_ids'] as List<dynamic>? ?? []).map((e) => e.toString()).toList(),
      blocks: (json['blocks'] as Map<String, dynamic>?) ?? {},
      markdownCache: json['markdown_cache'] as String?,
    );
  }
}

class SemanticSearchHit {
  final ItemSummary item;
  final int score;
  final String reason;

  const SemanticSearchHit({
    required this.item,
    required this.score,
    required this.reason,
  });

  factory SemanticSearchHit.fromJson(Map<String, dynamic> json) {
    return SemanticSearchHit(
      item: ItemSummary.fromJson(json['item'] as Map<String, dynamic>),
      score: json['score'] as int? ?? 0,
      reason: json['reason'] as String? ?? '',
    );
  }
}

class SemanticSearchResult {
  final String query;
  final bool usedAi;
  final List<String> expandedTerms;
  final List<SemanticSearchHit> hits;
  final String? fallbackNote;

  const SemanticSearchResult({
    required this.query,
    required this.usedAi,
    required this.expandedTerms,
    required this.hits,
    this.fallbackNote,
  });

  factory SemanticSearchResult.fromJson(Map<String, dynamic> json) {
    return SemanticSearchResult(
      query: json['query'] as String? ?? '',
      usedAi: json['used_ai'] as bool? ?? true,
      expandedTerms: (json['expanded_terms'] as List<dynamic>? ?? []).map((e) => e.toString()).toList(),
      hits: (json['hits'] as List<dynamic>? ?? [])
          .map((e) => SemanticSearchHit.fromJson(e as Map<String, dynamic>))
          .toList(),
      fallbackNote: json['fallback_note'] as String?,
    );
  }
}
