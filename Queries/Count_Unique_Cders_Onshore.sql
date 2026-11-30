DECLARE @StartDate DATE = '2026-01-01';
DECLARE @EndDate   DATE = '2026-12-31';

-- =========================
-- MRM: Coder Volume (US Only) - 1 row = 1 chart
-- PY2024 and below  -> Reports.ChartOps_CoderReportDataSnapshot
-- PY2025 and above  -> Kosmos.ChartOps.CoderReportData
-- =========================
WITH MRM_CoderVolume AS (

    -- =========================
    -- MRM: PY2024 and below
    -- =========================
    SELECT
        DATEFROMPARTS(YEAR(C.CompletedDate), MONTH(C.CompletedDate), 1) AS MonthStart,
        C.CODER_MS_ID,
        COUNT(*) AS ChartsCompleted
    FROM Reports.ChartOps_CoderReportDataSnapshot C
    INNER JOIN Kosmos.ChartOps.MRL_HeadCount_History H
        ON C.CODER_MS_ID = H.CH_MSDomainID
    WHERE
        C.CompletedDate >= @StartDate
        AND C.CompletedDate < DATEADD(DAY, 1, EOMONTH(@EndDate))
        AND C.CODER_MS_ID IS NOT NULL
        AND H.Site = 'US'
        AND C.GCM_PROJECT_YEAR < 2024
    GROUP BY
        DATEFROMPARTS(YEAR(C.CompletedDate), MONTH(C.CompletedDate), 1),
        C.CODER_MS_ID

    UNION ALL

    -- =========================
    -- MRM: PY2025 and above
    -- =========================
    SELECT
        DATEFROMPARTS(YEAR(C.CompletedDate), MONTH(C.CompletedDate), 1) AS MonthStart,
        C.CODER_MS_ID,
        COUNT(*) AS ChartsCompleted
    FROM Kosmos.ChartOps.CoderReportData C
    INNER JOIN Kosmos.ChartOps.MRL_HeadCount_History H
        ON C.CODER_MS_ID = H.CH_MSDomainID
    WHERE
        C.CompletedDate >= @StartDate
        AND C.CompletedDate < DATEADD(DAY, 1, EOMONTH(@EndDate))
        AND C.CODER_MS_ID IS NOT NULL
        AND H.Site = 'US'
        AND C.GCM_PROJECT_YEAR >= 2024
    GROUP BY
        DATEFROMPARTS(YEAR(C.CompletedDate), MONTH(C.CompletedDate), 1),
        C.CODER_MS_ID
),

MRM_Agg AS (
    SELECT
        MonthStart,
        COUNT(*) AS MRM_Total_Coders,
        SUM(CASE WHEN ChartsCompleted >= 30  THEN 1 ELSE 0 END) AS MRM_Coders_30Plus,
        SUM(CASE WHEN ChartsCompleted >= 100 THEN 1 ELSE 0 END) AS MRM_Coders_100Plus
    FROM MRM_CoderVolume
    GROUP BY MonthStart
),

-- =========================
-- SF/Episource: Coder Volume
-- =========================
SF_CoderVolume AS (
    SELECT
        DATEFROMPARTS(YEAR(L1FinsihTimestamp), MONTH(L1FinsihTimestamp), 1) AS MonthStart,
        L1User,
        COUNT(DISTINCT CodingSummaryID) AS ChartsCompleted
    FROM KOSMOS.Ireland.vwEpisourceCodingSummary
    WHERE
        L1FinsihTimestamp >= @StartDate
        AND L1FinsihTimestamp < DATEADD(DAY, 1, EOMONTH(@EndDate))
        AND L1User IS NOT NULL
        AND Status LIKE '9%'
        AND L1User <> 'NLP System User'
        AND CodingLocation = 'Onshore'
    GROUP BY
        DATEFROMPARTS(YEAR(L1FinsihTimestamp), MONTH(L1FinsihTimestamp), 1),
        L1User
),

SF_Agg AS (
    SELECT
        MonthStart,
        COUNT(*) AS SF_Total_Coders,
        SUM(CASE WHEN ChartsCompleted >= 30  THEN 1 ELSE 0 END) AS SF_Coders_30Plus,
        SUM(CASE WHEN ChartsCompleted >= 100 THEN 1 ELSE 0 END) AS SF_Coders_100Plus
    FROM SF_CoderVolume
    GROUP BY MonthStart
)

SELECT
    FORMAT(COALESCE(M.MonthStart, S.MonthStart), 'yyyy-MM') AS [Month],

    ISNULL(M.MRM_Total_Coders, 0)   AS MRM_Total_Coders,
    ISNULL(M.MRM_Coders_30Plus, 0)  AS MRM_Coders_30Plus,
    ISNULL(M.MRM_Coders_100Plus, 0) AS MRM_Coders_100Plus,

    ISNULL(S.SF_Total_Coders, 0)    AS SF_Total_Coders,
    ISNULL(S.SF_Coders_30Plus, 0)   AS SF_Coders_30Plus,
    ISNULL(S.SF_Coders_100Plus, 0)  AS SF_Coders_100Plus

FROM MRM_Agg M
FULL OUTER JOIN SF_Agg S
    ON M.MonthStart = S.MonthStart
ORDER BY [Month];