/* ==============================================================
   CoderQA Open Inventory – Daily Snapshot
   AUDITOR WORK ITEMS ONLY

   WorkItemType = CoderQA_NonAIER or CoderQA_AIER
   Replaces DataSource column — no separate Auditor label needed.

   1. CoderQA_NonAIER → [Kosmos].[ChartOps].vw_MRM_CQA_OpenInventory
   2. CoderQA_AIER    → [Kosmos].[ChartOps].[MRM_CQA_AIER_ChartDetails]
   Note: QA→CQA rename (Sep 2026 CoderQA release); [Open Barcode] is now [Open Workitems].
   ============================================================== */

DECLARE @sla_days      INT  = 20;
DECLARE @lookback_days INT  = 30;
DECLARE @today         DATE = CAST(GETDATE() AS DATE);
DECLARE @start_date    DATE = DATEADD(DAY, -@lookback_days, @today);

/* ==============================================================
   SOURCE 1: CoderQA_NonAIER
   ============================================================== */
;WITH CQA_NonAIER AS (
    SELECT DISTINCT
        CAST(cqa.[LT Status Date]               AS DATE)                        AS SnapshotDate,
        CAST(cqa.[Coding Complete Date]         AS DATE)                        AS StartDate,
        ISNULL(CAST(cqa.[Project Year]          AS VARCHAR(10)),  '(Unknown)')  AS Project_Year,
        ISNULL(CAST(cqa.[Business Segment]      AS VARCHAR(100)), '(Unknown)')  AS BusinessSegment,
        ISNULL(CAST(cqa.[GCM Client Code]       AS VARCHAR(100)), '(Unknown)')  AS Client,
        ISNULL(CAST(cqa.[Program]               AS VARCHAR(100)), '(Unknown)')  AS Program,
        cqa.[BARCODE]                                                           AS Barcode,
        cqa.[Open Workitems]                                                      AS Open_Flag,
        cqa.[Age]                                                               AS DaysOld,
        cqa.[LT WI Status]                                                      AS WI_Status,
        'CoderQA_NonAIER'                                                       AS WorkItemType  -- ✅ renamed from DataSource
    FROM [Kosmos].[ChartOps].vw_MRM_CQA_OpenInventory cqa
    WHERE cqa.[LT Employee Location]  = 'US'
      AND cqa.[Open Workitems]        = 1
      AND cqa.[Program]               NOT IN ('HEDIS')
      AND cqa.[LT WI Status]          IN (
            'AUD - NEW',
            'AUD - ASSIGNED',
            'AUD - INPROGRESS',
            'AUD - ESCALATED'
          )
      AND CAST(cqa.[LT Status Date]   AS DATE) >= @start_date
      AND CAST(cqa.[LT Status Date]   AS DATE) <= @today
      AND cqa.[Coding Complete Date]  IS NOT NULL
),

/* ==============================================================
   SOURCE 2: CoderQA_AIER
   ============================================================== */
CQA_AIER AS (
    SELECT DISTINCT
        CAST(aier.[LT_Status_Date]              AS DATE)                        AS SnapshotDate,
        CAST(aier.[Coding_Complete_Date]        AS DATE)                        AS StartDate,
        ISNULL(CAST(aier.[GCM_PROJECT_YEAR]     AS VARCHAR(10)),  '(Unknown)')  AS Project_Year,
        ISNULL(CAST(aier.[GCM_BUSINESS_SEGMENT] AS VARCHAR(100)), '(Unknown)')  AS BusinessSegment,
        ISNULL(CAST(aier.[GCM_Client_CD]        AS VARCHAR(100)), '(Unknown)')  AS Client,
        ISNULL(CAST(aier.[GCM_PROGRAM_NAME]     AS VARCHAR(100)), '(Unknown)')  AS Program,
        aier.[BARCODE]                                                          AS Barcode,
        1                                                                       AS Open_Flag,
        DATEDIFF(
            DAY,
            CAST(aier.[Coding_Complete_Date]    AS DATE),
            CAST(aier.[LT_Status_Date]          AS DATE)
        )                                                                       AS DaysOld,
        aier.[LT_WI_STATUS]                                                     AS WI_Status,
        'CoderQA_AIER'                                                          AS WorkItemType  -- ✅ fixed duplicate AS + renamed
    FROM [Kosmos].[ChartOps].[MRM_CQA_AIER_ChartDetails] aier
    WHERE aier.[LT_Emp_Location]      = 'US'
      AND aier.[Status]               = 'Open'
      AND aier.[GCM_PROGRAM_NAME]     NOT IN ('HEDIS')
      AND aier.[LT_WI_STATUS]         IN (
            'AUD - NEW',
            'AUD - ASSIGNED',
            'AUD - INPROGRESS',
            'AUD - ESCALATED'
          )
      AND CAST(aier.[LT_Status_Date]  AS DATE) >= @start_date
      AND CAST(aier.[LT_Status_Date]  AS DATE) <= @today
      AND aier.[Coding_Complete_Date] IS NOT NULL
),

/* ==============================================================
   Stack Both Sources
   ============================================================== */
AllInventory AS (
    SELECT * FROM CQA_NonAIER
    UNION ALL
    SELECT * FROM CQA_AIER
)

/* ==============================================================
   Final Aggregation
   ============================================================== */
SELECT
    ai.SnapshotDate,
    ai.WorkItemType,                                                        -- ✅ CoderQA_NonAIER or CoderQA_AIER
    ai.Project_Year,
    ai.BusinessSegment,
    ai.Client,
    ai.Program,

    /* Review Type */
    CASE
        WHEN ai.Program IN ('CR', 'CRPL')                   THEN 'Physician'
        WHEN ai.Program IN ('HCR', 'HCRPL')                 THEN 'Hospital'
        WHEN ai.Program = 'PAF'                             THEN 'IOA'
        WHEN ai.Program = 'HOUSECALLS'                      THEN 'Housecalls'
        WHEN ai.Program IN ('ACARADV', 'MARADVRET')         THEN 'RADV'
        ELSE 'Physician'
    END                                                                     AS Review_Type,

    /* Program Bucket */
    CASE
        WHEN ai.Program IN ('CR', 'CRPL', 'HCR', 'HCRPL')  THEN 'Chart_Review'
        WHEN ai.Program = 'PAF'                             THEN 'IOA'
        WHEN ai.Program = 'HOUSECALLS'                      THEN 'Housecalls'
        WHEN ai.Program IN ('ACARADV', 'MARADVRET')         THEN 'RADV'
        ELSE 'Chart_Review'
    END                                                                     AS Program_Bucket,

    SUM(ai.Open_Flag)                                                       AS Total_Open_WorkItems,

    AVG(ai.DaysOld)                                                         AS Avg_DaysOld,
    MIN(ai.DaysOld)                                                         AS Min_DaysOld,
    MAX(ai.DaysOld)                                                         AS Max_DaysOld,

    SUM(CASE WHEN ai.DaysOld <  @sla_days THEN ai.Open_Flag ELSE 0 END)    AS Total_Under_20d,
    SUM(CASE WHEN ai.DaysOld >= @sla_days THEN ai.Open_Flag ELSE 0 END)    AS Total_Over_20d

FROM AllInventory ai
GROUP BY
    ai.SnapshotDate,
    ai.WorkItemType,                -- ✅ was ai.DataSource
    ai.Project_Year,
    ai.BusinessSegment,
    ai.Client,
    ai.Program

ORDER BY
    ai.SnapshotDate,
    ai.WorkItemType,                -- ✅ was ai.DataSource
    ai.Project_Year,
    ai.BusinessSegment,
    ai.Client,
    ai.Program;