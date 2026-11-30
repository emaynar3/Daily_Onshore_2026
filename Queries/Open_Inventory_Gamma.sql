
/* ==============================================================
   True Daily Open Inventory Trend
   Point-in-time: items OPEN on each day within the lookback window
   
   @lookback_days  → controls how many days appear in the output
   @item_lookback  → controls how far back we pull work items
                     (captures long-running items started well before
                      the reporting window)
   ============================================================== */

DECLARE @sla_days      INT  = 20;
DECLARE @lookback_days INT  = 30;    -- output window (DateSpine)
DECLARE @item_lookback INT  = 365;   -- item history net (how old items can be)
DECLARE @today         DATE = CAST(GETDATE() AS DATE);
DECLARE @start_date    DATE = DATEADD(DAY, -@lookback_days, @today);   -- spine start
DECLARE @item_start    DATE = DATEADD(DAY, -@item_lookback, @today);   -- item net start

/* ==============================================================
   Date Spine – one row per day in the REPORTING window only
   (@lookback_days controls this — e.g. last 30 days)
   ============================================================== */
;WITH DateSpine AS (
    SELECT @start_date AS SnapshotDate
    UNION ALL
    SELECT DATEADD(DAY, 1, SnapshotDate)
    FROM DateSpine
    WHERE SnapshotDate < @today
),

/* ==============================================================
   Base Work Items – wide net using @item_lookback
   Captures items started up to 365 days ago that may still
   be open within the reporting window
   ============================================================== */
WorkItemData AS (
    SELECT
        CAST(g.WorkItemStartDate AS DATE)       AS StartDate,
        CAST(g.WorkItemEndDate    AS DATE)       AS CompletedDate,
        ISNULL(g.ClientName,     '(Unknown)')   AS Client,
        ISNULL(g.BusinessSegment,'(Unknown)')   AS BusinessSegment,
        ISNULL(g.Program,        '(Unknown)')   AS Program,
        ISNULL(g.WorkItemType,   '(Unknown)')   AS WorkItemType,
        g.Kosmos_WorkItemId,
        g.OffshoreRestrictFlag,
        CAST(g.CreatedDate AS DATE)             AS CreatedDate
    FROM [Kosmos].[Gammasuite].[GammasuiteReporting_QA] AS g
    WHERE g.Program         IN ('CR','HCR','PAF')
      AND g.BusinessSegment  = 'MCARE'
      AND g.WorkItemStartDate IS NOT NULL
      -- ✅ Wide net: items started up to @item_lookback days ago
      AND g.WorkItemStartDate >= @item_start
      AND g.WorkItemStartDate <= @today
      -- ✅ Include if still open OR completed within/after the reporting window
      AND (
            g.WorkItemStatus <> 'Completed'
            OR CAST(g.WorkItemEndDate AS DATE) >= @start_date
          )
),

/* ==============================================================
   Cross-join: each work item × each snapshot day where it was OPEN
   Open = Started ON or BEFORE snapshot day
          AND (not yet completed OR completed AFTER snapshot day)
   ============================================================== */
DailyOpenInventory AS (
    SELECT
        d.SnapshotDate,
        w.Client,
        w.BusinessSegment,
        w.Program,
        w.WorkItemType,
        w.Kosmos_WorkItemId,
        w.OffshoreRestrictFlag,
        -- ✅ Age computed AS OF snapshot day — not today
        DATEDIFF(DAY, w.StartDate, d.SnapshotDate) AS DaysOld_AtSnapshot
    FROM DateSpine      d
    INNER JOIN WorkItemData w
        ON  w.StartDate    <= d.SnapshotDate     -- item had already started
        AND (
              w.CompletedDate IS NULL             -- still open
              OR w.CompletedDate > d.SnapshotDate -- completed AFTER this snapshot day
            )
)

/* ==============================================================
   Final Aggregation
   ============================================================== */
SELECT
    SnapshotDate,
    Client,
    BusinessSegment,

    Program,

    /* Review Type */
    CASE
        WHEN Program IN ('CR','CRPL')           THEN 'Physician'
        WHEN Program IN ('HCR','HCRPL')         THEN 'Hospital'
        WHEN Program = 'PAF'                    THEN 'IOA'
        WHEN Program = 'HOUSECALLS'             THEN 'Housecalls'
        WHEN Program IN ('ACARADV','MARADVRET') THEN 'RADV'
        
        ELSE 'Physician'
    END                                         AS Review_Type,

    /* Program Bucket */
    CASE
        WHEN Program IN ('CR','CRPL','HCR','HCRPL') THEN 'Chart_Review'
        WHEN Program = 'PAF'                        THEN 'IOA'
        WHEN Program = 'HOUSECALLS'                 THEN 'Housecalls'
        WHEN Program IN ('ACARADV','MARADVRET')     THEN 'RADV'
        ELSE 'Chart_Review'
    END                                         AS Program_Bucket,

    WorkItemType,

    -- ✅ True open inventory count on that snapshot day
    COUNT(*)                                    AS Total_Open_WorkItems,

    -- Overall age metrics AS OF snapshot day
    AVG(DaysOld_AtSnapshot)                     AS Avg_DaysOld,
    MIN(DaysOld_AtSnapshot)                     AS Min_DaysOld,
    MAX(DaysOld_AtSnapshot)                     AS Max_DaysOld,

    -- Onshore metrics
    COUNT(CASE WHEN OffshoreRestrictFlag = 1 THEN 1 END)                AS Onshore_WorkItems,
    AVG(CASE WHEN OffshoreRestrictFlag = 1 THEN DaysOld_AtSnapshot END) AS Avg_Onshore_DaysOld,

    -- Offshore metrics
    COUNT(CASE WHEN OffshoreRestrictFlag = 0 THEN 1 END)                AS Offshore_WorkItems,
    AVG(CASE WHEN OffshoreRestrictFlag = 0 THEN DaysOld_AtSnapshot END) AS Avg_Offshore_DaysOld,

    -- Under / Over SLA buckets (overall)
    COUNT(CASE WHEN DaysOld_AtSnapshot <  @sla_days THEN 1 END)         AS Total_Under_20d,
    COUNT(CASE WHEN DaysOld_AtSnapshot >= @sla_days THEN 1 END)         AS Total_Over_20d,

    -- Under / Over SLA buckets – Onshore
    COUNT(CASE WHEN OffshoreRestrictFlag = 1 AND DaysOld_AtSnapshot <  @sla_days THEN 1 END) AS Onshore_Under_20d,
    COUNT(CASE WHEN OffshoreRestrictFlag = 1 AND DaysOld_AtSnapshot >= @sla_days THEN 1 END) AS Onshore_Over_20d,

    -- Under / Over SLA buckets – Offshore
    COUNT(CASE WHEN OffshoreRestrictFlag = 0 AND DaysOld_AtSnapshot <  @sla_days THEN 1 END) AS Offshore_Under_20d,
    COUNT(CASE WHEN OffshoreRestrictFlag = 0 AND DaysOld_AtSnapshot >= @sla_days THEN 1 END) AS Offshore_Over_20d

FROM DailyOpenInventory
GROUP BY
    SnapshotDate,
    Client,
    BusinessSegment,
    Program,
    WorkItemType
ORDER BY
    SnapshotDate,
    Client,
    BusinessSegment,
    Program,
    WorkItemType

OPTION (MAXRECURSION 100);  -- covers up to 100-day DateSpine; increase if @lookback_days > 100