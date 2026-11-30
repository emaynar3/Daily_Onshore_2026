/* ============================================================
   Monthly + Yearly Quality Metrics (MRM Blind + AIER + Episource)
   FIXES:
   - Year rows now consolidate correctly (YearNum preserved in GROUPING SETS)
   - MRM date field: CQ_Completed_Date
   - AIER filters: IU_Emp_Location='US', Score_Type='HCC', Scoring_Model IN ('V28','V24')
   - Completeness "good score": 1 - (Missed / SUM(Completeness_den - 1))
   - Adds yearly consolidation rows: '2025', '2026'
   ============================================================ */

DECLARE @StartDate date = '2025-03-01';
DECLARE @EndDate   date = '2026-12-31';

;WITH Months AS (
    /* Month spine: inclusive @StartDate month, exclusive @EndDate month */
    SELECT CAST(DATEFROMPARTS(YEAR(@StartDate), MONTH(@StartDate), 1) AS date) AS MonthStart
    UNION ALL
    SELECT DATEADD(MONTH, 1, MonthStart)
    FROM Months
    WHERE DATEADD(MONTH, 1, MonthStart) < @EndDate
),
Years AS (
    SELECT DISTINCT YEAR(MonthStart) AS YearNum
    FROM Months
),
Spine AS (
    /* Monthly rows */
    SELECT
        YEAR(MonthStart)  AS YearNum,
        MONTH(MonthStart) AS MonthNum,
        FORMAT(MonthStart, 'yyyy-MM') AS MonthLabel
    FROM Months

    UNION ALL

    /* Yearly consolidation rows (MonthNum=13 to sort after Dec) */
    SELECT
        YearNum,
        13 AS MonthNum,
        CAST(YearNum AS varchar(4)) AS MonthLabel
    FROM Years
),

/* =========================
   Blind (Non-AIER) Aggregate
   ========================= */
BlindAgg AS (
    SELECT
        d.YearNum,
        CASE WHEN GROUPING(d.MonthStart) = 1 THEN 13 ELSE MONTH(d.MonthStart) END AS MonthNum,
        SUM(d.Coder_Accuracy_den)          AS Blind_Acc_Den,
        SUM(d.Coder_Valid)                 AS Blind_Valid,
        SUM(d.Coder_Completeness_den - 1)  AS Blind_Comp_AdjDen,
        SUM(d.Coder_Missed)                AS Blind_Missed
    FROM (
        SELECT
            CAST(DATEFROMPARTS(YEAR(CQ_Completed_Date), MONTH(CQ_Completed_Date), 1) AS date) AS MonthStart,
            YEAR(CQ_Completed_Date) AS YearNum,
            Coder_Accuracy_den,
            Coder_Valid,
            Coder_Completeness_den,
            Coder_Missed
        FROM [Kosmos].[ChartOps].[MRM_CQA_Completed]
        WHERE
            CQ_Completed_Date >= @StartDate
            AND CQ_Completed_Date <  @EndDate
            AND IU_Emp_Location = 'US'
            AND Score_Type = 'HCC'
            AND Scoring_Model <> 'RX'
    ) d
    GROUP BY GROUPING SETS
    (
        ( d.YearNum, d.MonthStart ),  -- monthly
        ( d.YearNum )                 -- yearly
    )
),

/* =========================
   AIER Aggregate
   ========================= */
AIERAgg AS (
    SELECT
        d.YearNum,
        CASE WHEN GROUPING(d.MonthStart) = 1 THEN 13 ELSE MONTH(d.MonthStart) END AS MonthNum,
        SUM(d.Coder_Accuracy_den)          AS AIER_Acc_Den,
        SUM(d.Coder_Valid)                 AS AIER_Valid,
        SUM(d.Coder_Completeness_den)  AS AIER_Comp_AdjDen,
        SUM(d.Coder_Missed)                AS AIER_Missed
    FROM (
        SELECT
            CAST(DATEFROMPARTS(YEAR(CQ_Completed_Date), MONTH(CQ_Completed_Date), 1) AS date) AS MonthStart,
            YEAR(CQ_Completed_Date) AS YearNum,
            Coder_Accuracy_den,
            Coder_Valid,
            Coder_Completeness_den,
            Coder_Missed
        FROM [Kosmos].[ChartOps].[MRM_CQA_AIER_Completed]
        WHERE
            CQ_Completed_Date >= @StartDate
            AND CQ_Completed_Date <  @EndDate
            AND IU_Emp_Location = 'US'
            AND Score_Type = 'HCC'
            AND Scoring_Model IN ('V28','V24')
    ) d
    GROUP BY GROUPING SETS
    (
        ( d.YearNum, d.MonthStart ),  -- monthly
        ( d.YearNum )                 -- yearly
    )
),

/* =========================
   Episource Aggregate
   ========================= */
EpiAgg AS (
    SELECT
        d.YearNum,
        CASE WHEN GROUPING(d.MonthStart) = 1 THEN 13 ELSE MONTH(d.MonthStart) END AS MonthNum,
        SUM(d.NumOfCoderEnteredCodes) AS Epi_Entered,
        SUM(d.NumOfCorrectCodes)      AS Epi_Correct
    FROM (
        SELECT
            CAST(DATEFROMPARTS(YEAR(DeliveredTimestamp), MONTH(DeliveredTimestamp), 1) AS date) AS MonthStart,
            YEAR(DeliveredTimestamp) AS YearNum,
            NumOfCoderEnteredCodes,
            NumOfCorrectCodes
        FROM Kosmos.Ireland.vwEpisourceCodingSummary
        WHERE
            DeliveredTimestamp >= @StartDate
            AND DeliveredTimestamp <  @EndDate
            AND Status = '9 - Delivered'
            AND CodingLocation = 'Onshore'
            AND L2FinishTimestamp IS NOT NULL
    ) d
    GROUP BY GROUPING SETS
    (
        ( d.YearNum, d.MonthStart ),  -- monthly
        ( d.YearNum )                 -- yearly
    )
)

SELECT
    s.MonthLabel AS [Month],

    /* Blind (Non-AIER) */
    CAST(1.0 * b.Blind_Valid / NULLIF(b.Blind_Acc_Den, 0) AS decimal(10,4)) AS [%Blind_Accuracy_Score],
    CAST(1.0 - (1.0 * b.Blind_Missed / NULLIF(b.Blind_Comp_AdjDen, 0)) AS decimal(10,4)) AS [%Blind_Completeness_Score],

    /* AIER */
    CAST(1.0 * a.AIER_Valid / NULLIF(a.AIER_Acc_Den, 0) AS decimal(10,4)) AS [%AIER_Accuracy_Score],
    CAST(1.0 - (1.0 * a.AIER_Missed / NULLIF(a.AIER_Comp_AdjDen, 0)) AS decimal(10,4)) AS [%AIER_Completeness_Score],

    /* MRM consolidated (Blind + AIER) */
    CAST(
        1.0 * (COALESCE(b.Blind_Valid,0) + COALESCE(a.AIER_Valid,0))
        / NULLIF((COALESCE(b.Blind_Acc_Den,0) + COALESCE(a.AIER_Acc_Den,0)), 0)
        AS decimal(10,4)
    ) AS [%MRM_Accuracy_Score],

    CAST(
        1.0 - (
            1.0 * (COALESCE(b.Blind_Missed,0) + COALESCE(a.AIER_Missed,0))
            / NULLIF((COALESCE(b.Blind_Comp_AdjDen,0) + COALESCE(a.AIER_Comp_AdjDen,0)), 0)
        )
        AS decimal(10,4)
    ) AS [%MRMCompleteness_Score],

    /* Episource accuracy */
    CAST(1.0 * e.Epi_Correct / NULLIF(e.Epi_Entered, 0) AS decimal(10,4)) AS [%Epi_Accuracy],

    /* Overall accuracy (MRM + Episource) */
    CAST(
        1.0 * (COALESCE(b.Blind_Valid,0) + COALESCE(a.AIER_Valid,0) + COALESCE(e.Epi_Correct,0))
        / NULLIF((COALESCE(b.Blind_Acc_Den,0) + COALESCE(a.AIER_Acc_Den,0) + COALESCE(e.Epi_Entered,0)), 0)
        AS decimal(10,4)
    ) AS [%Overall_Accuracy_Score],

    /* Overall completeness = MRM completeness (Epi has no completeness metric) */
    CAST(
        1.0 - (
            1.0 * (COALESCE(b.Blind_Missed,0) + COALESCE(a.AIER_Missed,0))
            / NULLIF((COALESCE(b.Blind_Comp_AdjDen,0) + COALESCE(a.AIER_Comp_AdjDen,0)), 0)
        )
        AS decimal(10,4)
    ) AS [%Overall_Completeness_Score]

FROM Spine s
LEFT JOIN BlindAgg b
    ON b.YearNum = s.YearNum AND b.MonthNum = s.MonthNum
LEFT JOIN AIERAgg a
    ON a.YearNum = s.YearNum AND a.MonthNum = s.MonthNum
LEFT JOIN EpiAgg e
    ON e.YearNum = s.YearNum AND e.MonthNum = s.MonthNum
ORDER BY s.YearNum, s.MonthNum
OPTION (MAXRECURSION 1000);