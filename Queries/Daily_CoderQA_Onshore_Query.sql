DECLARE @StartDate DATE = '2026-01-01';
DECLARE @EndDate   DATE = '2026-12-31';

WITH qa_base AS (

    /* =========================
       Non‑AIER QA (AR_TimeSpent appears to be MINUTES)
       ========================= */
    SELECT
        CAST(CQ_Completed_Date AS DATE)           AS Work_Date,
        GCM_CLIENT_CD                            AS Client,
        GCM_BUSINESS_SEGMENT                     AS Segment,
        GCM_PROGRAM_NAME                         AS Program,
        AR_Emp_MSID,
        AR_TimeSpent / 60.0                      AS Hours,          -- ✅ FIX
        CAST([Completed Barcodes] AS INT)        AS Chart_Count,
        'NonAIER'                                AS QA_Source
    FROM [Kosmos].[ChartOps].MRM_CQA_Completed
    WHERE
        CQ_Completed_Date BETWEEN @StartDate AND @EndDate
        AND AR_Emp_Location = 'US'
        AND Score_Type = 'Workitem'
        AND [Completed Barcodes] IS NOT NULL

    UNION ALL

    /* =========================
       AIER QA (AR_TimeSpent appears to be MINUTES)
       ========================= */
    SELECT
        CAST(CQ_Completed_Date AS DATE)           AS Work_Date,
        GCM_CLIENT_CD                            AS Client,
        GCM_BUSINESS_SEGMENT                     AS Segment,
        GCM_PROGRAM_NAME                         AS Program,
        AR_Emp_MSID,
        AR_TimeSpent / 60.0                      AS Hours,          -- ✅ FIX (keep)
        CAST([Completed Barcodes] AS INT)        AS Chart_Count,
        'AIER'                                   AS QA_Source
    FROM [Kosmos].[ChartOps].MRM_CQA_AIER_Completed
    WHERE
        CQ_Completed_Date BETWEEN @StartDate AND @EndDate
        AND AR_Emp_Location = 'US'
        AND Score_Type = 'Workitem'
        AND [Completed Barcodes] IS NOT NULL
)

SELECT
    Work_Date,
    Client,
    Segment,

    CASE
        WHEN Program IN ('CR','CRPL')            THEN 'Physician'
        WHEN Program IN ('HCR','HCRPL')          THEN 'Hospital'
        WHEN Program = 'PAF'                     THEN 'IOA'
        WHEN Program = 'HOUSECALLS'              THEN 'Housecalls'
        WHEN Program IN ('ACARADV','MARADVRET')  THEN 'RADV'
        ELSE 'Physician'
    END AS Review_Type,

    CASE
        WHEN Program IN ('CR','CRPL','HCR','HCRPL') THEN 'Chart_Review'
        WHEN Program = 'PAF'                        THEN 'IOA'
        WHEN Program = 'HOUSECALLS'                THEN 'Housecalls'
        WHEN Program IN ('ACARADV','MARADVRET')    THEN 'RADV'
        ELSE 'Chart_Review'
    END AS Program_Bucket,

    AR_Emp_MSID,
    QA_Source,
    SUM(Chart_Count)                 AS Chart_Count,
    SUM(Hours)                       AS Hours,
    'Coder_QA'                       AS Work_Function

FROM qa_base
GROUP BY
    Work_Date,
    Client,
    Segment,
    Program,
    AR_Emp_MSID,
    QA_Source
ORDER BY
    Work_Date,
    Client,
    AR_Emp_MSID;