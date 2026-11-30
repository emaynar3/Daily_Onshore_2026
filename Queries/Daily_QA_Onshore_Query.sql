
DECLARE @StartDate DATE = '2026-01-01';
DECLARE @EndDate   DATE = '2026-12-31';

WITH Base AS (
    SELECT
        CAST(p.WorkItemEndDate AS DATE) AS StatusDate,

        p.ClientName AS Client,
        p.ProjectYear AS Project_Year,
        p.WorkItemType AS Work_Function,
        p.Program,
        p.AuditorUserName,

        /* Measures */
        p.CountWorkItems AS Chart_Count,
        p.MinutesAuditorWorked

-- Anchor all production metrics to completion date
-- to avoid double counting and partial-day allocation

    FROM [Kosmos].[GammaSuite].[GammaSuiteReporting_ProductionByUser] p
    WHERE p.WorkItemEndDate >= @StartDate
      AND p.WorkItemEndDate < DATEADD(DAY, 1, @EndDate)
      AND  p.WorkItemType <> 'RADV Coding'
       AND (
            p.AuditorLocation LIKE '%US%'
         OR p.AuditorLocation LIKE '%Onshore%'
         OR p.AuditorLocation LIKE '%On-Shore%'
      )
      AND p.MinutesAuditorWorked IS NOT NULL
),

Enriched AS (
    SELECT
        StatusDate,
        Client,
        Project_Year,
        Work_Function,
        AuditorUserName,
        Chart_Count,
        MinutesAuditorWorked,

        /* Review Type */
        CASE
            WHEN Program IN ('CR','CRPL')    THEN 'Physician'
            WHEN Program IN ('HCR','HCRPL')  THEN 'Hospital'
            WHEN Program = 'PAF'             THEN 'IOA'
            WHEN Program = 'HOUSECALLS'      THEN 'Housecalls'
            WHEN Program IN ('ACARADV','MARADVRET') THEN 'RADV'
            ELSE 'Physician'
        END AS Review_Type,

        /* Program Bucket */
        CASE
            WHEN Program IN ('CR','CRPL','HCR','HCRPL') THEN 'Chart_Review'
            WHEN Program = 'PAF'                        THEN 'IOA'
            WHEN Program = 'HOUSECALLS'                THEN 'Housecalls'
            WHEN Program IN ('ACARADV','MARADVRET')    THEN 'RADV'
            ELSE 'Chart_Review'
        END AS Program_Bucket

    FROM Base
),

SliceAgg AS (
    SELECT
        StatusDate,
        Client,
        Program_Bucket,
        Review_Type,
        Work_Function,
        Project_Year,

        COUNT(DISTINCT AuditorUserName) AS Slice_Auditors,
        SUM(Chart_Count) AS Chart_Count,
        SUM(MinutesAuditorWorked) / 60.0 AS Slice_Prod_Hours

    FROM Enriched
    GROUP BY
        StatusDate,
        Client,
        Program_Bucket,
        Review_Type,
        Work_Function,
        Project_Year
),

DailyAgg AS (
    SELECT
        StatusDate,
        COUNT(DISTINCT AuditorUserName) AS Daily_QA_Auditors,
        SUM(MinutesAuditorWorked) / 60.0 AS Daily_QA_Prod_Hours,
        SUM(MinutesAuditorWorked) / 60.0
            / NULLIF(COUNT(DISTINCT AuditorUserName), 0)
            AS Daily_Avg_QA_Hours_Per_Auditor
    FROM Enriched
    GROUP BY StatusDate
)

SELECT
    s.StatusDate,
    s.Client,
    s.Program_Bucket,
    s.Review_Type,
    s.Work_Function,
    s.Project_Year,

    s.Chart_Count,
    s.Slice_Prod_Hours,
    s.Slice_Auditors,

    d.Daily_QA_Auditors,
    d.Daily_QA_Prod_Hours,
    d.Daily_Avg_QA_Hours_Per_Auditor,

    /* CPH */
    CASE
        WHEN s.Slice_Prod_Hours > 0
        THEN s.Chart_Count / s.Slice_Prod_Hours
        ELSE NULL
    END AS CPH,

    /* Share of QA time */
    s.Slice_Prod_Hours / NULLIF(d.Daily_QA_Prod_Hours, 0)
        AS Share_of_Daily_QA_Time

FROM SliceAgg s
JOIN DailyAgg d
  ON s.StatusDate = d.StatusDate
ORDER BY
    s.StatusDate,
    s.Client;